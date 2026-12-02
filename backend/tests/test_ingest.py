import json
import subprocess
import sys
import types
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ingestion import harvest as harvest_module
from ingestion import index as index_module
from ingestion import sync as sync_module
from ingestion import (
    ingest, journal, locking, paths, reporting, settings as ingestion_settings,
    sync_state,
)


class FakeRecord:
    def __init__(self, metadata, identifier=None, datestamp=None):
        self.metadata = metadata
        if identifier is not None or datestamp is not None:
            self.header = type(
                "Header",
                (),
                {"identifier": identifier, "datestamp": datestamp},
            )()


def make_metadata(title, description, url="http://x/1.pdf", creators=None, date=None):
    metadata = {
        "title": [title],
        "description": [description],
        "identifier": [url],
        "creator": creators if creators is not None else ["A", "B"],
    }
    if date is not None:
        metadata["date"] = [date]
    return metadata


# ---------- harvest ----------
def harvest_into(tmp_path, **kwargs):
    """Harvest with its resume state confined to `tmp_path`, as production does.

    Without this the journal lands in the real `data/temp/` and one test would
    resume from another test's pages.
    """
    kwargs.setdefault("output", tmp_path / "clean.json")
    kwargs["temp_dir"] = tmp_path / "temp"
    return harvest_module.harvest(**kwargs)


def test_harvest_skips_admin_short_and_broken_records(tmp_path):
    records = [
        object(),  # record without `.metadata` (deleted/broken)
        FakeRecord(make_metadata("Penilaian Sejawat", "x" * 100)),  # administrative
        FakeRecord(make_metadata("Tanpa Abstrak", "pendek")),  # <= 50 characters
        FakeRecord(make_metadata("Layak", "a" * 60, date="2024")),
    ]

    output = tmp_path / "clean.json"
    items = harvest_into(tmp_path, target=10, records=records)

    assert len(items) == 1
    assert items[0]["title"] == "Layak"
    assert items[0]["date"] == "2024"
    assert items[0]["creators"] == ["A", "B"]
    assert json.loads(output.read_text(encoding="utf-8")) == items


def test_harvest_fills_default_date(tmp_path):
    items = harvest_into(
        tmp_path, target=10, records=[FakeRecord(make_metadata("Judul", "a" * 60))]
    )
    # Stored as data (it is displayed to users), so it stays Indonesian.
    assert items[0]["date"] == "Tanggal tidak diketahui"


def test_harvest_journal_preserves_oai_datestamp(tmp_path):
    records = [
        FakeRecord(
            make_metadata("Journal paper", "a" * 60),
            identifier="oai:test:journal",
            datestamp="2026-11-28",
        )
    ]

    items = harvest_into(tmp_path, target=10, records=records)
    journal_items, _ = journal._read_journal(
        paths.harvest_paths(tmp_path / "temp")["journal"]
    )

    assert items[0]["oai_datestamp"] == "2026-11-28"
    assert journal_items[0]["oai_identifier"] == "oai:test:journal"
    assert journal_items[0]["oai_datestamp"] == "2026-11-28"


def test_harvest_stops_at_target(tmp_path):
    records = [FakeRecord(make_metadata(f"J{i}", "a" * 60)) for i in range(10)]
    assert len(harvest_into(tmp_path, target=3, records=records)) == 3


def test_harvest_rejects_bad_target(tmp_path):
    with pytest.raises(ValueError, match="--target"):
        harvest_into(tmp_path, target=0, records=[])


def test_harvest_drops_empty_creator_entries(tmp_path):
    # An empty <dc:creator/> reaches us as None inside the list. The full-corpus
    # harvest contains such records, and joining them used to abort the index.
    items = harvest_into(
        tmp_path,
        target=10,
        records=[FakeRecord(make_metadata("Judul", "a" * 60, creators=[None, "A"]))],
    )
    assert items[0]["creators"] == ["A"]


def test_harvest_skips_a_record_it_cannot_parse(tmp_path, caplog):
    # One malformed record must not throw away the records around it. The
    # repository serves a few of these, and the cursor is page-granular, so the
    # record will not be seen again -- the warning is the only trace.
    class Exploding(dict):
        def get(self, key, default=None):
            if key == "title":
                raise TypeError("sequence item 1: expected str instance, NoneType found")
            return super().get(key, default)

    records = [
        FakeRecord(make_metadata("Baik 1", "a" * 60), identifier="oai:good1"),
        FakeRecord(Exploding(make_metadata("Rusak", "a" * 60)), identifier="oai:bad"),
        FakeRecord(make_metadata("Baik 2", "a" * 60), identifier="oai:good2"),
    ]
    stats: dict = {}

    with caplog.at_level("WARNING"):
        items = harvest_into(tmp_path, target=10, records=records, stats=stats)

    assert [item["title"] for item in items] == ["Baik 1", "Baik 2"]
    assert stats["skipped"] == 1

    skipped = [r for r in caplog.records if r.getMessage() == "harvest skipped record"]
    assert len(skipped) == 1
    assert skipped[0].extra_data == {
        "id": "oai:bad",
        "reason": "TypeError: sequence item 1: expected str instance, NoneType found",
    }


def test_harvest_skipped_count_reaches_the_run_summary(tmp_path, monkeypatch):
    import dataclasses

    data_dir = tmp_path / "data"
    monkeypatch.setattr(
        ingestion_settings,
        "_current",
        dataclasses.replace(
            ingestion_settings.get(),
            ingest_json_path=str(data_dir / "d.json"),
            temp_dir=str(data_dir / "temp"),
        ),
    )

    def fake_harvest(**kwargs):
        kwargs["stats"].update({"scanned": 900, "skipped": 3})
        return [{"title": "A"}]

    monkeypatch.setattr(ingest, "harvest", fake_harvest)

    assert ingest.main(["--harvest", "--fresh"]) == 0

    entry = json.loads((data_dir / "history.json").read_text(encoding="utf-8"))
    assert entry["records_skipped"] == 3
    assert entry["records_harvested"] == 1


def test_harvest_journals_records_and_writes_output(tmp_path):
    records = [FakeRecord(make_metadata(f"J{i}", "a" * 60)) for i in range(3)]

    harvest_into(tmp_path, target=10, records=records)

    journal = tmp_path / "temp" / "harvest.jsonl"
    lines = [json.loads(l) for l in journal.read_text(encoding="utf-8").splitlines()]
    assert [entry["title"] for entry in lines] == ["J0", "J1", "J2"]
    # The identifier rides along so a replayed page can be deduplicated...
    assert all("_identifier" in entry for entry in lines)
    # ...but it must not leak into the document the index build consumes.
    output = json.loads((tmp_path / "clean.json").read_text(encoding="utf-8"))
    assert all("_identifier" not in item for item in output)

def test_harvest_preserves_oai_identity_and_datestamp(tmp_path):
    record = FakeRecord(
        make_metadata("Record A", "a" * 60),
        identifier="oai:eprints2.undip.ac.id:12345",
        datestamp="2026-11-28",
    )

    items = harvest_into(tmp_path, target=10, records=[record])

    assert items[0]["oai_identifier"] == "oai:eprints2.undip.ac.id:12345"
    assert items[0]["oai_datestamp"] == "2026-11-28"

    output = json.loads((tmp_path / "clean.json").read_text(encoding="utf-8"))
    assert output[0]["oai_identifier"] == "oai:eprints2.undip.ac.id:12345"
    assert output[0]["oai_datestamp"] == "2026-11-28"



def test_harvest_resumes_from_the_journal_without_refetching(tmp_path):
    first = [
        FakeRecord(make_metadata(f"A{i}", "a" * 60), identifier=f"oai:{i}")
        for i in range(2)
    ]
    harvest_into(tmp_path, target=2, records=first)

    # Second run: the endpoint offers the same records again from the top.
    second = [
        FakeRecord(make_metadata("A0", "a" * 60), identifier="oai:0"),
        FakeRecord(make_metadata("A1", "a" * 60), identifier="oai:1"),
        FakeRecord(make_metadata("B0", "a" * 60), identifier="oai:2"),
    ]
    items = harvest_into(tmp_path, target=3, records=second)

    assert [item["title"] for item in items] == ["A0", "A1", "B0"]
    assert [item["oai_identifier"] for item in items] == [
        "oai:0",
        "oai:1",
        "oai:2",
    ]


def test_harvest_at_target_does_not_append_one_more(tmp_path):
    # Resuming with the target already met must be a no-op: a top-up request for
    # the same number used to fetch one extra record.
    records = [
        FakeRecord(make_metadata(f"A{i}", "a" * 60), identifier=f"oai:{i}")
        for i in range(2)
    ]
    harvest_into(tmp_path, target=2, records=records)

    again = harvest_into(
        tmp_path,
        target=2,
        records=[FakeRecord(make_metadata("X", "a" * 60), identifier="oai:x")],
    )

    assert [item["title"] for item in again] == ["A0", "A1"]


def test_harvest_records_without_an_identifier_are_still_kept(tmp_path):
    # Dedup depends on the header identifier; a stream without one must still
    # yield documents rather than silently dropping them.
    items = harvest_into(
        tmp_path, target=10, records=[FakeRecord(make_metadata("Tanpa ID", "a" * 60))]
    )
    assert [item["title"] for item in items] == ["Tanpa ID"]


def test_harvest_fresh_flag_discards_the_journal(tmp_path):
    harvest_into(
        tmp_path, target=1, records=[FakeRecord(make_metadata("Lama", "a" * 60))]
    )

    items = harvest_into(
        tmp_path,
        target=10,
        records=[FakeRecord(make_metadata("Baru", "a" * 60))],
        fresh=True,
    )

    assert [item["title"] for item in items] == ["Baru"]
    output = json.loads((tmp_path / "clean.json").read_text(encoding="utf-8"))
    assert [item["title"] for item in output] == ["Baru"]


def _write_journal_lines(temp_dir, items):
    """Write journal lines the way `commit_page` does, identifier included."""
    journal = paths.harvest_paths(temp_dir)["journal"]
    journal.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for item in items:
        payload = dict(item)
        payload["_identifier"] = item["oai_identifier"]
        lines.append(json.dumps(payload, ensure_ascii=False))
    journal.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    return journal


def _corpus_item(title, identifier):
    return {
        "title": title,
        "creators": ["A"],
        "description": "a" * 60,
        "url": "http://x/1.pdf",
        "date": "2024",
        "oai_identifier": identifier,
        "oai_datestamp": "2026-11-20",
    }


def _harvest_settings(tmp_path, monkeypatch):
    """Point the harvest's output and temp dir at `tmp_path`, as production does.

    `harvest_paths` falls back to the configured temp dir, and the pending-sync
    check reads it too, so both must name the same sandbox directory.
    """
    import dataclasses

    settings = dataclasses.replace(
        ingestion_settings.SETTINGS,
        ingest_json_path=str(tmp_path / "clean.json"),
        temp_dir=str(tmp_path / "temp"),
    )
    monkeypatch.setattr(ingestion_settings, "_current", settings)
    return settings


def _pending_sync(settings, items):
    path = paths.sync_pending_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({
            "endpoint": settings.oai_endpoint,
            "changes": [
                {"identifier": item["oai_identifier"], "item": item} for item in items
            ],
        }),
        encoding="utf-8",
    )
    return path


def test_harvest_does_not_resume_a_journal_an_interrupted_sync_left_stale(
    tmp_path, monkeypatch
):
    # A --sync that died after rewriting the journal but before rewriting
    # documents.json leaves the journal post-sync and the corpus pre-sync. The
    # journal now lists a record the sync had withdrawn, so resuming from it
    # would hand that record straight back to the corpus.
    settings = _harvest_settings(tmp_path, monkeypatch)
    withdrawn = _corpus_item("Withdrawn", "oai:test:delete")
    _write_existing_documents(
        tmp_path / "clean.json", [_corpus_item("Kept", "oai:test:kept")]
    )
    _write_journal_lines(
        tmp_path / "temp",
        [_corpus_item("Kept", "oai:test:kept"), withdrawn],
    )
    _pending_sync(settings, [withdrawn])
    paths.harvest_paths()["state"].write_text(
        json.dumps({"next_token": "offset=100", "scanned": 2}), encoding="utf-8"
    )

    items = harvest_into(
        tmp_path,
        target=10,
        records=[FakeRecord(make_metadata("New", "a" * 60), identifier="oai:test:new")],
    )

    # The withdrawn record never reaches the corpus, and the pending sync
    # survives so --sync can still replay it.
    assert [item["oai_identifier"] for item in items] == [
        "oai:test:kept",
        "oai:test:new",
    ]
    output = json.loads((tmp_path / "clean.json").read_text(encoding="utf-8"))
    assert [item["oai_identifier"] for item in output] == [
        "oai:test:kept",
        "oai:test:new",
    ]
    assert paths.sync_pending_path().exists()


def test_harvest_warns_when_the_rebuild_discards_an_unreadable_corpus(
    tmp_path, monkeypatch, caplog
):
    # An unreadable corpus rebuilds to an empty journal just like a corpus that
    # is genuinely empty, so the destructive case must be distinguishable in the
    # log: it discarded every record the journal held.
    settings = _harvest_settings(tmp_path, monkeypatch)
    withdrawn = _corpus_item("Withdrawn", "oai:test:delete")
    kept = _corpus_item("Kept", "oai:test:kept")
    (tmp_path / "clean.json").write_text("not json at all", encoding="utf-8")
    _write_journal_lines(tmp_path / "temp", [kept, withdrawn])
    _pending_sync(settings, [withdrawn])

    with caplog.at_level("WARNING"):
        items = harvest_into(tmp_path, target=10, records=[])

    assert items == []
    assert json.loads((tmp_path / "clean.json").read_text(encoding="utf-8")) == []
    warnings = [
        record for record in caplog.records
        if record.getMessage() == "harvest journal discarded, corpus unreadable"
    ]
    assert len(warnings) == 1
    assert warnings[0].levelname == "WARNING"
    assert warnings[0].extra_data == {
        "reason": "oai_sync_pending.json",
        "records": 2,
    }


def test_harvest_ignoring_a_stale_journal_keeps_the_cursor(tmp_path, monkeypatch):
    # Refetching the list from the top is expensive, so the rebuild keeps the
    # cursor: only the journal is replaced, not the resume point.
    settings = _harvest_settings(tmp_path, monkeypatch)
    withdrawn = _corpus_item("Withdrawn", "oai:test:delete")
    _write_existing_documents(tmp_path / "clean.json", [])
    _write_journal_lines(tmp_path / "temp", [withdrawn])
    _pending_sync(settings, [withdrawn])
    paths.harvest_paths()["state"].write_text(
        json.dumps({"next_token": "offset=100", "scanned": 2}), encoding="utf-8"
    )

    current = []

    def records_for(endpoint, token=None):
        current.append(token)
        return iter([])

    monkeypatch.setattr(harvest_module, "_default_records", records_for)
    harvest_into(tmp_path, target=10)

    assert current == ["offset=100"]


def test_harvest_still_resumes_when_no_sync_is_pending(tmp_path, monkeypatch):
    # Without a pending sync the journal is authoritative, so the resumed
    # record stays: nothing recorded that it was withdrawn.
    _harvest_settings(tmp_path, monkeypatch)
    _write_existing_documents(tmp_path / "clean.json", [])
    _write_journal_lines(tmp_path / "temp", [_corpus_item("Kept", "oai:test:kept")])

    items = harvest_into(
        tmp_path,
        target=10,
        records=[FakeRecord(make_metadata("New", "a" * 60), identifier="oai:test:new")],
    )

    assert [item["oai_identifier"] for item in items] == [
        "oai:test:kept",
        "oai:test:new",
    ]


def test_harvest_survives_a_torn_journal_line(tmp_path):
    journal = tmp_path / "temp" / "harvest.jsonl"
    journal.parent.mkdir(parents=True)
    good = {
        "title": "Utuh",
        "creators": [],
        "description": "a" * 60,
        "url": "u",
        "date": "2024",
        "_identifier": "x1",
    }
    journal.write_text(
        json.dumps(good) + '\n{"title": "terpo', encoding="utf-8"
    )

    items = harvest_into(
        tmp_path, target=10, records=[FakeRecord(make_metadata("Baru", "a" * 60))]
    )

    assert [item["title"] for item in items] == ["Utuh", "Baru"]


# ---------- harvest: OAI page boundaries ----------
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

    Both were measured against the live endpoint:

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
            for record in page:
                yield record

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._records)


def paged(title_prefix, count):
    return [
        FakeRecord(
            make_metadata(f"{title_prefix}{i}", "a" * 60),
            identifier=f"oai:{title_prefix}{i}",
        )
        for i in range(count)
    ]


def test_harvest_commits_the_cursor_at_each_page_boundary(tmp_path):
    # The cursor advances per page, not only at the end: that is what makes an
    # interrupted run resume instead of re-fetching the whole corpus.
    stream = FakePagedStream([paged("A", 2), paged("B", 2), paged("C", 2)])

    seen = []
    original = ingest._atomic_write

    def spy(path, text):
        if path.name == "harvest_state.json":
            seen.append(json.loads(text))
        original(path, text)

    ingest._atomic_write = spy
    try:
        harvest_into(tmp_path, target=100, records=stream)
    finally:
        ingest._atomic_write = original

    # Page 0 was requested without a token, so there is nothing to resume from
    # until page 1 has been read; after that the cursor names that page. The
    # final page leaves an empty buffer, so no fourth write happens.
    assert [entry["next_token"] for entry in seen] == [
        None,
        "offset=100",
        "offset=200",
    ]
    assert [entry["valid"] for entry in seen] == [2, 4, 6]


def test_harvest_cursor_names_the_page_read_not_the_next_one(tmp_path):
    # The regression this design exists for: sickle's own token is one page
    # ahead, and storing it lost 12 records on a live resume.
    pages = [paged("A", 2), paged("B", 2)]
    harvest_into(tmp_path, target=3, records=FakePagedStream(pages))

    state = json.loads(
        (tmp_path / "temp" / "harvest_state.json").read_text(encoding="utf-8")
    )
    # Stopped mid-page-2 (2 from A + 1 from B), so the page being read is still
    # page 2 -- and sickle's own token says offset=200, i.e. page 3.
    assert state["next_token"] == "offset=100"
    assert state["valid"] == 3


def test_harvest_resume_sends_the_saved_cursor(tmp_path, monkeypatch):
    pages = [paged("A", 2), paged("B", 2)]
    harvest_into(tmp_path, target=3, records=FakePagedStream(pages))

    asked = {}

    class FakeSickle:
        def __init__(self, endpoint):
            pass

        def ListRecords(self, **params):
            asked.update(params)
            return iter([FakeRecord(make_metadata("Z", "a" * 60), identifier="oai:z")])

    import sickle

    monkeypatch.setattr(sickle, "Sickle", FakeSickle)
    items = harvest_into(tmp_path, target=5, records=None)

    assert asked["resumptionToken"] == "offset=100"
    assert asked["metadataPrefix"] == "oai_dc"
    # The resume continues from page 2; the fake endpoint stands in for it and
    # yields Z. Records of page 1 are not refetched.
    assert [item["title"] for item in items] == ["A0", "A1", "B0", "Z"]


def test_harvest_first_page_has_no_cursor_to_resume_from(tmp_path, monkeypatch):
    # A crash during the first page restarts from the top: the request carried
    # no token, so nothing else is possible.
    harvest_into(tmp_path, target=10, records=FakePagedStream([paged("A", 2)]))

    state = json.loads(
        (tmp_path / "temp" / "harvest_state.json").read_text(encoding="utf-8")
    )
    assert state["next_token"] is None

    asked = {}

    class FakeSickle:
        def __init__(self, endpoint):
            pass

        def ListRecords(self, **params):
            asked.update(params)
            return iter([FakeRecord(make_metadata("Z", "a" * 60), identifier="oai:z")])

    import sickle

    monkeypatch.setattr(sickle, "Sickle", FakeSickle)
    harvest_into(tmp_path, target=3, records=None)

    assert "resumptionToken" not in asked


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


def _write_existing_documents(path, items):
    path.write_text(json.dumps(items), encoding="utf-8")
    return path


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
    _write_existing_documents(output, existing)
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


def test_incremental_harvest_writes_the_journal_before_the_corpus(tmp_path):
    # A crash between these two writes must leave the journal post-sync and the
    # corpus pre-sync; the reverse leaves the journal behind the corpus, which a
    # later --harvest resume would silently undo. Nothing else pins the order.
    output = _write_existing_documents(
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

    ingest._atomic_write = spy
    try:
        sync_module.incremental_harvest(
            output=output,
            temp_dir=temp_dir,
            now=now,
            sickle_client=client,
        )
    finally:
        ingest._atomic_write = original

    # Both writes happened, journal first.
    assert order == ["journal", "corpus"], order


def test_incremental_harvest_writes_the_journal_before_the_corpus_on_replay(
    tmp_path,
):
    # The replay path (a pending sync from an interrupted run) makes the same
    # two writes and must keep the same order.
    output = _write_existing_documents(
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

    ingest._atomic_write = spy
    try:
        sync_module.incremental_harvest(output=output, temp_dir=temp_dir)
    finally:
        ingest._atomic_write = original

    assert order == ["journal", "corpus"], order


def test_incremental_harvest_initial_window_uses_latest_baseline_datestamp(tmp_path):
    output = _write_existing_documents(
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
    output = _write_existing_documents(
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
    output = _write_existing_documents(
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
    output = _write_existing_documents(tmp_path / "documents.json", original)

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
    output = _write_existing_documents(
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
    output = _write_existing_documents(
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


def test_incremental_harvest_replays_pending_changes_after_interruption(tmp_path):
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
    _write_existing_documents(output, original)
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

    replayed = sync_module.incremental_harvest(
        output=output,
        temp_dir=tmp_path / "temp",
        now=now,
        sickle_client=NoNetworkClient(),
    )

    assert replayed["deleted_identifiers"] == ["oai:test:delete"]
    assert replayed["state"] == first["state"]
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
    output = _write_existing_documents(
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
    output = _write_existing_documents(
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
    ):
        sync_module.incremental_harvest(
            output=output,
            temp_dir=tmp_path / "temp",
            sickle_client=FakeSyncClient([BrokenRecord()]),
        )

    assert output.read_text(encoding="utf-8") == original
    assert not (tmp_path / "temp" / "oai_sync_state.json").exists()


def test_incremental_harvest_classifies_missing_header_fields_as_blocked(tmp_path):
    output = _write_existing_documents(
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


def test_main_persists_greppable_oai_record_failure(tmp_path, monkeypatch, caplog):
    import dataclasses

    data_dir = tmp_path / "data"
    monkeypatch.setattr(
        ingestion_settings,
        "_current",
        dataclasses.replace(
            ingestion_settings.get(),
            ingest_json_path=str(data_dir / "documents.json"),
            temp_dir=str(data_dir / "temp"),
        ),
    )
    monkeypatch.setattr(ingest, "ingest_lock", lambda: nullcontext())

    def blocked_sync(**kwargs):
        raise harvest_module.OAIRecordError(
            "OAI_RECORD_BLOCKED: record 'oai:test:broken' has no valid metadata"
        )

    monkeypatch.setattr(ingest, "incremental_harvest", blocked_sync)

    with caplog.at_level("ERROR"):
        assert ingest.main(["--sync"]) == 1

    marker = json.loads(
        (data_dir / "oai_sync_failure.json").read_text(encoding="utf-8")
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


def test_successful_sync_clears_previous_oai_failure_marker(tmp_path, monkeypatch):
    import dataclasses

    data_dir = tmp_path / "data"
    temp_dir = data_dir / "temp"
    temp_dir.mkdir(parents=True)
    monkeypatch.setattr(
        ingestion_settings,
        "_current",
        dataclasses.replace(
            ingestion_settings.get(),
            ingest_json_path=str(data_dir / "documents.json"),
            temp_dir=str(temp_dir),
        ),
    )
    marker = data_dir / "oai_sync_failure.json"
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
    monkeypatch.setattr(ingest, "save_incremental_sync_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(ingest, "_write_run_summary", lambda **kwargs: None)

    assert ingest.main(["--sync"]) == 0
    assert not marker.exists()





@pytest.mark.parametrize(
    "extra_args",
    [
        ["--query", "example"],
        ["--index"],
        ["--harvest"],
        ["--upsert"],
        ["--all"],
    ],
)
def test_main_sync_rejects_other_operation_flags(monkeypatch, extra_args):
    monkeypatch.setattr(
        ingest,
        "ingest_lock",
        lambda: pytest.fail("--sync flag conflicts must be rejected before locking"),
    )

    with pytest.raises(SystemExit) as exc_info:
        ingest.main(["--sync", *extra_args])

    assert exc_info.value.code == 2


@pytest.mark.parametrize("override", ["--json", "--db"])
def test_main_sync_refuses_per_run_corpus_or_database_overrides(
    tmp_path, monkeypatch, override
):
    import dataclasses

    data_dir = tmp_path / "configured"
    settings = dataclasses.replace(
        ingestion_settings.SETTINGS,
        ingest_json_path=str(data_dir / "documents.json"),
        db_path=str(data_dir / "vector_db"),
        temp_dir=str(data_dir / "temp"),
    )
    monkeypatch.setattr(ingestion_settings, "_current", settings)

    lock_calls = []
    monkeypatch.setattr(
        ingest,
        "ingest_lock",
        lambda: lock_calls.append("lock") or nullcontext(),
    )
    monkeypatch.setattr(
        ingest,
        "incremental_harvest",
        lambda **kwargs: pytest.fail("sync must be rejected before harvesting"),
    )

    alternate = tmp_path / (
        "alternate.json" if override == "--json" else "alternate_db"
    )
    assert ingest.main(["--sync", override, str(alternate)]) == 1
    assert lock_calls == []


def test_main_all_resets_incremental_sync_state_after_harvest_and_index(
    tmp_path, monkeypatch
):
    import dataclasses

    data_dir = tmp_path / "data"
    temp_dir = data_dir / "temp"
    settings = dataclasses.replace(
        ingestion_settings.SETTINGS,
        ingest_json_path=str(data_dir / "documents.json"),
        temp_dir=str(temp_dir),
    )
    monkeypatch.setattr(ingestion_settings, "_current", settings)
    monkeypatch.setattr(ingest, "ingest_lock", lambda: nullcontext())

    state_path = paths.sync_state_path()
    pending_path = paths.sync_pending_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"last_until": "2026-11-29"}), encoding="utf-8")
    pending_path.write_text(json.dumps({"changes": []}), encoding="utf-8")

    events = []

    def fake_harvest(**kwargs):
        events.append("harvest")
        kwargs["stats"].update({"skipped": 0})
        return [{"title": "Fresh baseline"}]

    def fake_build_index(**kwargs):
        events.append("index")
        return 1

    monkeypatch.setattr(ingest, "harvest", fake_harvest)
    monkeypatch.setattr(ingest, "build_index", fake_build_index)
    monkeypatch.setattr(ingest, "_write_run_summary", lambda **kwargs: None)

    assert ingest.main(["--all"]) == 0

    assert events == ["harvest", "index"]
    assert not state_path.exists()
    assert not pending_path.exists()


def test_main_sync_commits_checkpoint_after_chroma_changes(tmp_path, monkeypatch, caplog):
    events = []
    sync_state = {
        "endpoint": ingestion_settings.SETTINGS.oai_endpoint,
        "granularity": "YYYY-MM-DD",
        "last_until": "2026-11-29",
    }

    monkeypatch.setattr(ingest, "ingest_lock", lambda: nullcontext())
    monkeypatch.setattr(
        ingest,
        "incremental_harvest",
        lambda **kwargs: (
            events.append("harvest")
            or {
                "state": sync_state,
                "deleted_identifiers": ["oai:test:deleted"],
                "records_seen": 1,
                "records_added": 0,
                "records_removed": 1,
                "tombstones": 1,
                "invalid": 0,
                "skipped": 3,
                "from": "2026-11-27",
                "until": "2026-11-29",
            }
        ),
    )

    def fake_upsert(**kwargs):
        events.append("upsert")
        kwargs["stats"].update({
            "updated": 0,
            "reembedded": 0,
            "metadata_updated": 0,
            "unchanged": 2,
            "documents": 2,
        })

    def fake_delete(identifiers, **kwargs):
        events.append(("delete", identifiers))
        return 1

    def fake_save(state, **kwargs):
        events.append(("checkpoint", state))

    monkeypatch.setattr(ingest, "upsert_index", fake_upsert)
    monkeypatch.setattr(ingest, "delete_index_records", fake_delete)
    monkeypatch.setattr(ingest, "save_incremental_sync_state", fake_save)
    run_summary = {}
    monkeypatch.setattr(
        ingest, "_write_run_summary", lambda **kwargs: run_summary.update(kwargs)
    )

    with caplog.at_level("INFO"):
        assert ingest.main(["--sync"]) == 0
    assert events[0:3] == [
        "harvest",
        "upsert",
        ("delete", ["oai:test:deleted"]),
    ]
    assert events[3] == ("checkpoint", sync_state)
    assert run_summary["counts"]["skipped"] == 3
    sync_complete = next(
        record for record in caplog.records
        if record.getMessage() == "stage complete"
        and record.extra_data.get("stage") == "sync"
    )
    assert sync_complete.extra_data["skipped"] == 3


def test_main_sync_uses_real_upsert_index(tmp_path, monkeypatch):
    import dataclasses
    from pathlib import Path

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    json_path = _write_json(data_dir, n=2)
    db_path = tmp_path / "vector_db"
    settings = dataclasses.replace(
        ingestion_settings.SETTINGS,
        ingest_json_path=str(json_path),
        db_path=str(db_path),
        temp_dir=str(data_dir / "temp"),
    )
    monkeypatch.setattr(ingestion_settings, "_current", settings)

    client = FakeClient()
    index_module.build_index(
        json_path=json_path,
        model=FakeModel(),
        client=client,
        temp_dir=settings.temp_dir,
    )

    sync_state = {
        "endpoint": settings.oai_endpoint,
        "granularity": "YYYY-MM-DD",
        "last_until": "2026-11-29",
    }

    def fake_incremental_harvest(**kwargs):
        path = kwargs["output"]
        items = json.loads(Path(path).read_text(encoding="utf-8"))
        items[0]["date"] = "2025"
        Path(path).write_text(json.dumps(items), encoding="utf-8")
        return {
            "state": sync_state,
            "deleted_identifiers": [],
            "records_seen": 1,
            "records_added": 0,
            "records_removed": 0,
            "tombstones": 0,
            "invalid": 0,
            "skipped": 0,
            "from": "2026-11-27",
            "until": "2026-11-29",
            "granularity": "YYYY-MM-DD",
        }

    monkeypatch.setattr(ingest, "ingest_lock", lambda: nullcontext())
    monkeypatch.setattr(ingest, "incremental_harvest", fake_incremental_harvest)
    monkeypatch.setattr(
        ingest.chromadb, "PersistentClient", lambda path: client
    )
    monkeypatch.setattr(ingest, "save_incremental_sync_state", lambda *a, **k: None)
    monkeypatch.setattr(ingest, "_clear_sync_failure", lambda: None)
    run_summary = {}
    monkeypatch.setattr(
        ingest, "_write_run_summary", lambda **kwargs: run_summary.update(kwargs)
    )

    assert ingest.main(["--sync"]) == 0

    updated_items = json.loads(json_path.read_text(encoding="utf-8"))
    updated_id = index_module._record_id(updated_items[0])
    stored_metadata = client.collection.records[updated_id]["metadata"]
    assert stored_metadata["date"] == "2025"
    assert run_summary["counts"]["documents_metadata_updated"] == 1
    assert run_summary["counts"]["documents_reembedded"] == 0
    assert client.collection.count() == 2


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


# ---------- index ----------
class FakeEmbeddings(list):
    def tolist(self):
        return list(self)


class FakeModel:
    def encode(self, documents, batch_size=64, show_progress_bar=False):
        return FakeEmbeddings([[1.0, 0.0] for _ in documents])


class FakeCollection:
    def __init__(self):
        self.metadata = {"hnsw:space": "cosine"}
        self.batches = []
        self.records = {}

    def add(self, ids, embeddings, metadatas, documents):
        self.batches.append({"ids": ids, "metadatas": metadatas, "documents": documents})
        for record_id, embedding, metadata, document in zip(
            ids, embeddings, metadatas, documents
        ):
            if record_id in self.records:
                raise ValueError(f"duplicate ID: {record_id}")
            self.records[record_id] = {
                "embedding": embedding,
                "metadata": metadata,
                "document": document,
            }

    def upsert(self, ids, embeddings, metadatas, documents):
        self.batches.append({"ids": ids, "metadatas": metadatas, "documents": documents})
        for record_id, embedding, metadata, document in zip(
            ids, embeddings, metadatas, documents
        ):
            self.records[record_id] = {
                "embedding": embedding,
                "metadata": metadata,
                "document": document,
            }

    def update(self, ids, metadatas):
        for record_id, metadata in zip(ids, metadatas):
            if record_id not in self.records:
                raise ValueError(f"unknown ID: {record_id}")
            self.records[record_id]["metadata"] = metadata

    def delete(self, ids):
        for record_id in ids:
            self.records.pop(record_id, None)

    def get(self, ids=None, include=None):
        selected = list(self.records) if ids is None else [
            record_id for record_id in ids if record_id in self.records
        ]
        result = {"ids": selected}
        if include and "metadatas" in include:
            result["metadatas"] = [
                self.records[record_id]["metadata"] for record_id in selected
            ]
        return result

    def count(self):
        return len(self.records)

    def modify(self, metadata=None, **kwargs):
        if metadata is not None:
            self.metadata = dict(metadata)


class FakeClient:
    def __init__(self, missing=False):
        self.collection = FakeCollection()
        self.deleted = None
        self.created_metadata = None
        self.missing = missing

    def delete_collection(self, name):
        if self.missing:
            import chromadb

            raise chromadb.errors.NotFoundError("no such collection")
        self.deleted = name
        self.collection.records.clear()
        # Keep batches as an operation history across collection replacement;
        # records remain the source of truth for the collection's current rows.

    def get_or_create_collection(self, name, metadata):
        self.created_metadata = metadata
        if not self.collection.records:
            self.collection.metadata = dict(metadata)
        return self.collection

    def get_collection(self, name):
        return self.collection


def _write_json(tmp_path, n=3):
    data = [
        {
            "title": f"Judul {i}",
            "creators": ["A", "B"],
            "description": "abstrak",
            "url": f"http://x/{i}.pdf",
            "date": "2024",
            "oai_identifier": f"oai:test:{i}",
            "oai_datestamp": "2026-11-28",
        }
        for i in range(n)
    ]
    json_path = tmp_path / "clean.json"
    json_path.write_text(json.dumps(data), encoding="utf-8")
    return json_path


def test_build_index_cosine_batches_and_metadata(tmp_path):
    json_path = _write_json(tmp_path)

    client = FakeClient()
    total = index_module.build_index(
        json_path=json_path, batch_size=2, model=FakeModel(), client=client
    )

    assert total == 3
    assert client.deleted == ingestion_settings.SETTINGS.collection_name
    assert client.created_metadata["hnsw:space"] == "cosine"
    assert client.created_metadata["embedding_model"] == ingestion_settings.SETTINGS.model_name
    assert client.created_metadata["id_scheme"] == index_module.INDEX_ID_SCHEME
    assert client.created_metadata["corpus_hash"]
    assert [len(b["ids"]) for b in client.collection.batches] == [2, 1]
    assert client.collection.batches[0]["metadatas"][0]["creators"] == "A, B"
    assert client.collection.batches[0]["documents"][0] == "Judul 0. abstrak"


def test_build_index_tolerates_missing_collection(tmp_path):
    # First build: deleting a collection that does not exist is not an error.
    client = FakeClient(missing=True)
    assert index_module.build_index(
        json_path=_write_json(tmp_path), model=FakeModel(), client=client
    ) == 3


def test_build_index_survives_null_creator_in_json(tmp_path):
    # JSON harvested by an older build can still contain nulls; rebuilding from
    # it must not crash after the model has already been loaded.
    data = [
        {
            "title": "Judul",
            "creators": [None, "A"],
            "description": "abstrak",
            "url": "http://x/1.pdf",
            "date": "2024",
        }
    ]
    json_path = tmp_path / "clean.json"
    json_path.write_text(json.dumps(data), encoding="utf-8")

    client = FakeClient()
    index_module.build_index(json_path=json_path, model=FakeModel(), client=client)

    assert client.collection.batches[0]["metadatas"][0]["creators"] == "A"


def test_build_index_rejects_empty_json(tmp_path):
    json_path = tmp_path / "clean.json"
    json_path.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        index_module.build_index(json_path=json_path, model=FakeModel(), client=FakeClient())


class CountingCollection(FakeCollection):
    """A fake collection that supports the resume and incremental read paths."""


class CountingClient(FakeClient):
    def __init__(self, collection=None, fail_after=None, refuse_delete=False):
        super().__init__()
        self.collection = collection or CountingCollection()
        self.fail_after = fail_after
        self.refuse_delete = refuse_delete

    def delete_collection(self, name):
        if self.refuse_delete:
            raise AssertionError("a resume must not delete the collection")
        super().delete_collection(name)

    def get_or_create_collection(self, name, metadata):
        self.created_metadata = metadata
        collection = self.collection
        if not collection.records:
            collection.metadata = dict(metadata)
        client = self
        fail_after = client.fail_after

        class Guarded:
            metadata = collection.metadata

            def add(self, ids, embeddings, metadatas, documents):
                added = collection.count()
                if fail_after is not None:
                    remaining = fail_after - added
                    if remaining <= 0:
                        raise KeyboardInterrupt("killed mid-insert")
                    if remaining < len(ids):
                        collection.add(
                            ids=ids[:remaining],
                            embeddings=embeddings[:remaining],
                            metadatas=metadatas[:remaining],
                            documents=documents[:remaining],
                        )
                        raise KeyboardInterrupt("killed mid-insert")
                collection.add(
                    ids=ids,
                    embeddings=embeddings,
                    metadatas=metadatas,
                    documents=documents,
                )

            def count(self):
                return collection.count()

            def get(self, ids=None, include=None):
                return collection.get(ids=ids, include=include)

            def upsert(self, ids, embeddings, metadatas, documents):
                collection.upsert(
                    ids=ids,
                    embeddings=embeddings,
                    metadatas=metadatas,
                    documents=documents,
                )

            def update(self, ids, metadatas):
                collection.update(ids=ids, metadatas=metadatas)

            def delete(self, ids):
                collection.delete(ids=ids)

        return Guarded()


def test_index_resume_skips_rows_already_stored(tmp_path):
    json_path = _write_json(tmp_path, n=4)
    temp = tmp_path / "temp"

    # First run dies after storing 2 of the 4 rows.
    first = CountingClient(fail_after=2)
    with pytest.raises(KeyboardInterrupt):
        index_module.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=first,
            batch_size=2,
            temp_dir=temp,
        )
    assert first.deleted == ingestion_settings.SETTINGS.collection_name
    assert first.collection.count() == 2

    # Second run: same corpus, so it continues. The collection survives and only
    # the missing rows are embedded and added.
    model = CountingModel()
    total = index_module.build_index(
        json_path=json_path,
        model=model,
        client=CountingClient(collection=first.collection, refuse_delete=True),
        batch_size=2,
        temp_dir=temp,
    )

    assert total == 4
    stored = [i for batch in first.collection.batches for i in batch["ids"]]
    expected = [
        index_module._record_id(item)
        for item in json.loads(json_path.read_text(encoding="utf-8"))
    ]
    assert stored == expected
    # Only the two missing rows were added, and (because the first run had
    # finished encoding before it died) no document was embedded again.
    assert model.calls == []


def test_index_resume_after_the_encode_phase(tmp_path):
    # A crash during encoding leaves vectors on disk; the rerun must not start
    # the model again from scratch.
    json_path = _write_json(tmp_path, n=4)
    temp = tmp_path / "temp"

    calls = []

    class DyingModel(FakeModel):
        def encode(self, documents, batch_size=64, show_progress_bar=False):
            calls.append(list(documents))
            if len(calls) > 1:
                raise KeyboardInterrupt("killed mid-encode")
            return FakeEmbeddings([[1.0, 0.0] for _ in documents])

    with pytest.raises(KeyboardInterrupt):
        index_module.build_index(
            json_path=json_path,
            model=DyingModel(),
            client=CountingClient(),
            embed_chunk_size=2,
            temp_dir=temp,
        )

    resumed_calls = []

    class ResumedModel(FakeModel):
        def encode(self, documents, batch_size=64, show_progress_bar=False):
            resumed_calls.append(list(documents))
            return FakeEmbeddings([[1.0, 0.0] for _ in documents])

    client = CountingClient()
    total = index_module.build_index(
        json_path=json_path,
        model=ResumedModel(),
        client=client,
        embed_chunk_size=2,
        temp_dir=temp,
    )

    assert total == 4
    # Only the two documents whose chunk never finished were encoded.
    assert resumed_calls == [["Judul 2. abstrak", "Judul 3. abstrak"]]
    assert client.collection.count() == 4


def test_index_restarts_when_the_corpus_changed(tmp_path):
    json_path = _write_json(tmp_path, n=4)
    temp = tmp_path / "temp"

    with pytest.raises(KeyboardInterrupt):
        index_module.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=CountingClient(fail_after=2),
            batch_size=2,
            temp_dir=temp,
        )

    # Same path, different content: `doc_2` may now be a different abstract, so
    # a partial collection cannot be topped up.
    _write_json(tmp_path, n=5)
    client = CountingClient()
    total = index_module.build_index(
        json_path=json_path, model=FakeModel(), client=client, temp_dir=temp
    )

    assert total == 5
    assert client.deleted == ingestion_settings.SETTINGS.collection_name
    assert [len(b["ids"]) for b in client.collection.batches] == [5]


def test_index_restarts_when_the_model_changed(tmp_path, monkeypatch):
    import dataclasses

    json_path = _write_json(tmp_path, n=4)
    temp = tmp_path / "temp"

    with pytest.raises(KeyboardInterrupt):
        index_module.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=CountingClient(fail_after=2),
            batch_size=2,
            temp_dir=temp,
        )

    # A partial collection embedded with another model is not a prefix of this
    # build: the stored vectors and the query model would disagree.
    monkeypatch.setattr(
        ingestion_settings,
        "_current",
        dataclasses.replace(ingestion_settings.get(), model_name="other/model"),
    )
    client = CountingClient()
    total = index_module.build_index(
        json_path=json_path, model=FakeModel(), client=client, temp_dir=temp
    )

    assert total == 4
    assert client.deleted == ingestion_settings.SETTINGS.collection_name


def test_index_resume_after_an_insert_kill_reuses_the_complete_cache(tmp_path):
    # A kill during inserting leaves a *finished* encode cache behind. The
    # resume must use it: re-encoding 48k abstracts because the insert was
    # interrupted would be the most expensive possible way to recover.
    json_path = _write_json(tmp_path, n=4)
    temp = tmp_path / "temp"

    with pytest.raises(KeyboardInterrupt):
        index_module.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=CountingClient(fail_after=2),
            embed_chunk_size=2,
            temp_dir=temp,
        )
    state = json.loads((temp / "index_state.json").read_text(encoding="utf-8"))
    assert state["phase"] == "building"
    assert (temp / "index_vectors.npy").exists()

    model = CountingModel()
    index_module.build_index(
        json_path=json_path,
        model=model,
        client=CountingClient(),
        embed_chunk_size=2,
        temp_dir=temp,
    )

    # Nothing was encoded again; the whole cache was reused.
    assert model.calls == []


def test_index_fresh_flag_clears_the_state(tmp_path):
    json_path = _write_json(tmp_path, n=4)
    temp = tmp_path / "temp"

    with pytest.raises(KeyboardInterrupt):
        index_module.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=CountingClient(fail_after=2),
            batch_size=2,
            temp_dir=temp,
        )
    assert (temp / "index_state.json").exists()

    client = CountingClient()
    index_module.build_index(
        json_path=json_path,
        model=FakeModel(),
        client=client,
        fresh=True,
        temp_dir=temp,
    )

    assert client.deleted == ingestion_settings.SETTINGS.collection_name
    # The marker and the cache are gone once the build finishes, so a later run
    # cannot resume against a build that already completed.
    assert not (temp / "index_state.json").exists()
    assert not (temp / "index_vectors.npy").exists()


def test_successful_index_leaves_no_resume_state(tmp_path):
    json_path = _write_json(tmp_path)
    temp = tmp_path / "temp"

    index_module.build_index(
        json_path=json_path,
        model=FakeModel(),
        client=CountingClient(),
        temp_dir=temp,
    )

    assert not (temp / "index_state.json").exists()
    assert not (temp / "index_vectors.npy").exists()








def test_build_index_skips_an_identical_stable_corpus(tmp_path):
    json_path = _write_json(tmp_path, n=2)
    client = FakeClient()
    index_module.build_index(json_path=json_path, model=FakeModel(), client=client)

    # The first build intentionally deletes/recreates the empty test collection.
    # Reset the observation so this assertion covers only the second invocation.
    client.deleted = None

    model = CountingModel()
    batches_before = len(client.collection.batches)
    total = index_module.build_index(
        json_path=json_path,
        model=model,
        client=client,
    )

    assert total == 2
    assert model.calls == []
    assert len(client.collection.batches) == batches_before
    assert client.deleted is None


def test_upsert_index_updates_only_changed_and_new_records(tmp_path):
    json_path = _write_json(tmp_path, n=3)
    client = FakeClient()
    index_module.build_index(json_path=json_path, model=FakeModel(), client=client)
    original_ids = list(client.collection.records)

    data = json.loads(json_path.read_text(encoding="utf-8"))
    data[0]["description"] = "abstrak yang telah diperbarui"
    data.append({
        "title": "Judul baru",
        "creators": ["C"],
        "description": "abstrak baru",
        "url": "http://x/new.pdf",
        "date": "2026",
        "oai_identifier": "oai:test:new",
        "oai_datestamp": "2026-11-29",
    })
    json_path.write_text(json.dumps(data), encoding="utf-8")

    model = CountingModel()
    stats = {}
    updated = index_module.upsert_index(
        json_path=json_path,
        model=model,
        client=client,
        batch_size=10,
        stats=stats,
    )

    assert updated == 2
    assert len(model.calls) == 1
    assert model.calls[0] == [
        "Judul 0. abstrak yang telah diperbarui",
        "Judul baru. abstrak baru",
    ]
    assert client.collection.count() == 4
    assert stats["updated"] == 2
    assert stats["unchanged"] == 2
    assert client.collection.records[original_ids[0]]["document"] == (
        "Judul 0. abstrak yang telah diperbarui"
    )





def test_upsert_index_refreshes_corpus_hash_for_following_full_index(tmp_path):
    json_path = _write_json(tmp_path, n=2)
    client = FakeClient()
    index_module.build_index(json_path=json_path, model=FakeModel(), client=client)

    data = json.loads(json_path.read_text(encoding="utf-8"))
    data[0]["description"] = "abstrak yang telah diperbarui"
    data.append({
        "title": "Judul baru",
        "creators": ["C"],
        "description": "abstrak baru",
        "url": "http://x/new.pdf",
        "date": "2026",
        "oai_identifier": "oai:test:new",
        "oai_datestamp": "2026-11-29",
    })
    json_path.write_text(json.dumps(data), encoding="utf-8")

    index_module.upsert_index(
        json_path=json_path,
        model=FakeModel(),
        client=client,
    )

    expected_fingerprint = index_module._corpus_fingerprint([
        f"{index_module._record_id(item)}:{index_module._index_payload(item)[1]['record_hash']}"
        for item in data
    ])
    assert client.collection.metadata["corpus_hash"] == expected_fingerprint

    # A subsequent full index sees the completed upsert as the current corpus
    # and must not delete the collection or re-embed its records.
    client.deleted = None
    batches_before = len(client.collection.batches)
    model = CountingModel()
    total = index_module.build_index(
        json_path=json_path,
        model=model,
        client=client,
    )

    assert total == len(data)
    assert model.calls == []
    assert client.deleted is None
    assert len(client.collection.batches) == batches_before


def test_upsert_index_updates_metadata_without_reembedding_text(tmp_path):
    json_path = _write_json(tmp_path, n=1)
    client = FakeClient()
    index_module.build_index(json_path=json_path, model=FakeModel(), client=client)
    record_id = next(iter(client.collection.records))

    data = json.loads(json_path.read_text(encoding="utf-8"))
    data[0]["creators"] = ["Author Baru"]
    data[0]["date"] = "2026"
    data[0]["oai_datestamp"] = "2026-11-29"
    json_path.write_text(json.dumps(data), encoding="utf-8")

    model = CountingModel()
    stats = {}
    updated = index_module.upsert_index(
        json_path=json_path,
        model=model,
        client=client,
        stats=stats,
    )

    assert updated == 1
    assert model.calls == []
    assert stats["metadata_updated"] == 1
    assert stats["reembedded"] == 0
    stored = client.collection.records[record_id]["metadata"]
    assert stored["creators"] == "Author Baru"
    assert stored["date"] == "2026"


def test_upsert_index_skips_unchanged_records_without_loading_model(tmp_path):
    json_path = _write_json(tmp_path, n=2)
    client = FakeClient()
    index_module.build_index(json_path=json_path, model=FakeModel(), client=client)

    model = CountingModel()
    stats = {}
    updated = index_module.upsert_index(
        json_path=json_path,
        model=model,
        client=client,
        stats=stats,
    )

    assert updated == 0
    assert model.calls == []
    assert stats["unchanged"] == 2
    assert client.collection.count() == 2


def test_upsert_index_requires_an_existing_collection(tmp_path):
    json_path = _write_json(tmp_path, n=2)

    class MissingCollectionClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.creation_attempted = False

        def get_collection(self, name):
            raise ingest.chromadb.errors.NotFoundError("missing collection")

        def get_or_create_collection(self, name, metadata):
            self.creation_attempted = True
            return super().get_or_create_collection(name, metadata)

    client = MissingCollectionClient()
    with pytest.raises(
        ValueError,
        match="collection does not exist.*run --index",
    ):
        index_module.upsert_index(
            json_path=json_path,
            model=FakeModel(),
            client=client,
        )

    assert not client.creation_attempted
    assert client.collection.count() == 0


def test_upsert_index_refuses_legacy_positional_collection(tmp_path):
    json_path = _write_json(tmp_path, n=2)

    class LegacyClient(FakeClient):
        def get_collection(self, name):
            self.collection.metadata = {
                "hnsw:space": "cosine",
                "embedding_model": ingestion_settings.SETTINGS.model_name,
            }
            return self.collection

    with pytest.raises(ValueError, match="positional IDs"):
        index_module.upsert_index(
            json_path=json_path,
            model=FakeModel(),
            client=LegacyClient(),
        )





def test_delete_index_records_removes_only_existing_oai_ids(tmp_path):
    json_path = _write_json(tmp_path, n=2)
    client = FakeClient()
    index_module.build_index(json_path=json_path, model=FakeModel(), client=client)

    removed = index_module.delete_index_records(
        ["oai:test:0", "oai:test:missing"],
        client=client,
    )

    assert removed == 1
    assert client.collection.count() == 1
    assert index_module._record_id(
        {"oai_identifier": "oai:test:0"}
    ) not in client.collection.records



def test_delete_index_records_rejects_a_mismatched_embedding_model():
    client = FakeClient()
    client.collection.metadata = {
        "hnsw:space": "cosine",
        "id_scheme": index_module.INDEX_ID_SCHEME,
        "embedding_model": "different-embedding-model",
    }

    with pytest.raises(ValueError, match="different embedding model"):
        index_module.delete_index_records(["oai:test:withdrawn"], client=client)

    assert client.collection.count() == 0


def test_record_id_requires_a_stable_identity():
    with pytest.raises(ValueError, match="no OAI identifier or document URL"):
        index_module._record_id({})

    oai_id = index_module._record_id({"oai_identifier": "oai:test:1"})
    url_id = index_module._record_id({"url": "https://example.org/paper.pdf"})
    assert oai_id != url_id
    assert oai_id == index_module._record_id(
        {"oai_identifier": "oai:test:1", "url": "https://example.org/other.pdf"}
    )


def test_build_index_rejects_records_without_stable_identity(tmp_path):
    json_path = tmp_path / "clean.json"
    json_path.write_text(
        json.dumps([{
            "title": "No identity",
            "creators": [],
            "description": "abstract",
            "url": "",
            "date": "2024",
        }]),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="no OAI identifier or document URL"):
        index_module.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=FakeClient(),
        )


def test_build_index_uses_stable_oai_ids(tmp_path):
    json_path = _write_json(tmp_path, n=2)
    client = FakeClient()
    index_module.build_index(json_path=json_path, model=FakeModel(), client=client)

    stored = list(client.collection.records)
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert stored == [
        index_module._record_id(item) for item in data
    ]
    assert all(record_id.startswith("record_") for record_id in stored)
    assert (
        client.collection.records[stored[0]]["metadata"]["oai_identifier"]
        == "oai:test:0"
    )


class CountingModel(FakeModel):
    def __init__(self):
        self.calls = []

    def encode(self, documents, batch_size=64, show_progress_bar=False):
        self.calls.append(list(documents))
        return FakeEmbeddings([[1.0, 0.0] for _ in documents])


def test_encode_in_chunks_makes_one_call_per_chunk(tmp_path):
    # A single silent `encode` over 48k abstracts is the hang-looking phase this
    # logging exists to expose; chunking must actually split the calls.
    data = [
        f"document {i}" for i in range(5)
    ]
    model = CountingModel()

    vectors = index_module._encode_in_chunks(model, data, chunk_size=2)

    assert len(vectors) == 5
    assert [len(call) for call in model.calls] == [2, 2, 1]


def test_harvest_accepts_a_custom_progress_every(tmp_path):
    records = [FakeRecord(make_metadata(f"J{i}", "a" * 60)) for i in range(5)]
    items = harvest_into(
        tmp_path,
        target=10,
        records=records,
        progress_every=2,
    )
    assert len(items) == 5


def test_ingest_lock_refuses_a_second_writer(tmp_path):
    pytest.importorskip("fcntl")
    lock = tmp_path / ".ingest.lock"

    with locking.ingest_lock(lock):
        with pytest.raises(locking.IngestLocked, match="already running"):
            with locking.ingest_lock(lock):
                pass

    # Released: a later run can take the lock again.
    with locking.ingest_lock(lock):
        pass


def test_run_summary_appends_to_history(tmp_path, monkeypatch):
    import dataclasses

    data_dir = tmp_path / "data"
    monkeypatch.setattr(
        ingestion_settings,
        "_current",
        dataclasses.replace(
            ingestion_settings.get(), ingest_json_path=str(data_dir / "d.json")
        ),
    )

    reporting._write_run_summary(
        status="ok",
        stage="harvest",
        started_at="2026-01-01T00:00:00+00:00",
        duration_s=12.5,
        counts={"records": 5, "documents": 3},
        resume_from={"records": 200, "scanned": 800},
    )
    reporting._write_run_summary(
        status="ok",
        stage="index",
        started_at="2026-01-02T00:00:00+00:00",
        duration_s=3.0,
        counts={"records": 500},
    )

    # Append-only JSONL, one line per run, and the first entry survives intact.
    lines = (data_dir / "history.json").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2

    first, second = (json.loads(line) for line in lines)
    assert first["records_harvested"] == 5
    assert first["documents_indexed"] == 3
    assert first["resume_from"] == {"records": 200, "scanned": 800}
    # A run that started from scratch says so, rather than omitting the key.
    assert second["resume_from"] is None
    assert second["stage"] == "index"


def test_failed_run_does_not_touch_history(tmp_path, monkeypatch, caplog):
    # The incident this guards: a traceback scrolls past and a --rm container
    # takes the only copy with it, so nothing says the run failed.
    import dataclasses

    monkeypatch.setattr(
        ingestion_settings,
        "_current",
        dataclasses.replace(
            ingestion_settings.get(), ingest_json_path=str(tmp_path / "d.json")
        ),
    )

    def boom(**kwargs):
        raise TypeError("sequence item 1: expected str instance, NoneType found")

    monkeypatch.setattr(ingest, "harvest", boom)

    with caplog.at_level("ERROR"):
        code = ingest.main(["--harvest"])

    assert code == 1
    # The rendered line is `[time] [ERROR] [ingest]: INGEST FAILED | stage=...`.
    # `caplog.text` goes through pytest's own handler, so assert on the record's
    # data rather than the formatted string, which is the formatter's business.
    failed = [r for r in caplog.records if r.getMessage() == "INGEST FAILED"]
    assert failed, caplog.text
    assert failed[0].extra_data["stage"] == "harvest"
    assert failed[0].extra_data["error"].startswith("TypeError: sequence item 1")

    # A failure must not be appended: /ready reads the last line as the state of
    # the data, and a failed run produced none.
    assert not (tmp_path / "history.json").exists()


def test_successful_run_records_what_it_resumed_from(tmp_path, monkeypatch):
    import dataclasses

    data_dir = tmp_path / "data"
    monkeypatch.setattr(
        ingestion_settings,
        "_current",
        dataclasses.replace(
            ingestion_settings.get(),
            ingest_json_path=str(data_dir / "d.json"),
            temp_dir=str(data_dir / "temp"),
        ),
    )
    journal = data_dir / "temp" / "harvest.jsonl"
    journal.parent.mkdir(parents=True)
    journal.write_text('{"title": "Lama"}\n{"title": "Lama 2"}\n', encoding="utf-8")
    (data_dir / "temp" / "harvest_state.json").write_text(
        json.dumps({"next_token": "offset%3D100", "scanned": 812, "valid": 2}),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        ingest,
        "harvest",
        lambda **kwargs: [{"title": "Lama"}, {"title": "Lama 2"}, {"title": "Baru"}],
    )

    assert ingest.main(["--harvest"]) == 0

    entry = json.loads((data_dir / "history.json").read_text(encoding="utf-8"))
    assert entry["records_harvested"] == 3
    assert entry["resume_from"] == {"records": 2, "scanned": 812}


def test_fresh_run_records_no_resume_state(tmp_path, monkeypatch):
    import dataclasses

    data_dir = tmp_path / "data"
    monkeypatch.setattr(
        ingestion_settings,
        "_current",
        dataclasses.replace(
            ingestion_settings.get(),
            ingest_json_path=str(data_dir / "d.json"),
            temp_dir=str(data_dir / "temp"),
        ),
    )
    monkeypatch.setattr(ingest, "harvest", lambda **kwargs: [{"title": "A"}])

    assert ingest.main(["--harvest"]) == 0

    entry = json.loads((data_dir / "history.json").read_text(encoding="utf-8"))
    assert entry["resume_from"] is None


# ---------- query demo ----------
class FakeQueryCollection:
    def query(self, query_embeddings, n_results, include):
        metadatas = [{"title": f"Judul {i}"} for i in range(3)]
        return {"metadatas": [metadatas], "distances": [[0.1, 0.2, 0.7]]}


def test_query_demo_uses_similarity_and_dense_rank():
    results = index_module.query_demo(
        "x",
        min_similarity=0.53,
        model=FakeModel(),
        collection=FakeQueryCollection(),
    )

    assert [item["peringkat"] for item in results] == [1, 2]
    assert [item["skor"] for item in results] == [0.9, 0.8]


def test_query_demo_can_be_empty():
    results = index_module.query_demo(
        "x",
        min_similarity=0.95,
        model=FakeModel(),
        collection=FakeQueryCollection(),
    )
    assert results == []


def test_query_demo_matches_api_ranking():
    # The demo must report exactly what POST /search would return, so both go
    # through the same `ranking.rank_results` helper.
    from service.app import rank_results

    raw = FakeQueryCollection().query([], n_results=3, include=[])
    expected = [
        r.model_dump() for r in rank_results(raw["metadatas"][0], raw["distances"][0], 0.53)
    ]
    assert (
        index_module.query_demo(
            "x", min_similarity=0.53, model=FakeModel(), collection=FakeQueryCollection()
        )
        == expected
    )


class StampCollection(CountingCollection):
    """A collection read back by a later run: it carries its own metadata."""

    def __init__(self, metadata=None):
        super().__init__()
        self.metadata = dict(metadata or {})


class ReopenClient(CountingClient):
    """A second run over the collection a finished build left behind.

    The collection keeps its rows and its metadata, so the only thing the run
    sees is what production would: no resume state, plus `corpus_hash` in the
    collection itself.
    """

    def get_or_create_collection(self, name, metadata):
        self.created_metadata = metadata
        return self.collection


def _completed(tmp_path, n=3, mutate=None):
    """A finished build: its JSON, its collection, and a client reopened on it."""
    json_path = _write_json(tmp_path, n=n)
    first = CountingClient()
    index_module.build_index(
        json_path=json_path,
        model=FakeModel(),
        client=first,
        batch_size=2,
        temp_dir=tmp_path / "temp",
    )
    collection = StampCollection(first.created_metadata)
    collection.batches = [dict(batch) for batch in first.collection.batches]
    collection.records = {
        record_id: dict(record)
        for record_id, record in first.collection.records.items()
    }
    if mutate is not None:
        mutate(collection)
    return json_path, collection, ReopenClient(collection=collection)


def test_unchanged_corpus_does_not_encode_or_insert(tmp_path):
    json_path, collection, client = _completed(tmp_path, n=3)
    model = CountingModel()
    original_batches = list(collection.batches)

    total = index_module.build_index(json_path=json_path, model=model, client=client)

    assert total == 3
    assert model.calls == []
    assert collection.batches == original_batches
    assert client.deleted is None


def test_up_to_date_logs_one_line(tmp_path, caplog):
    json_path, _, client = _completed(tmp_path, n=3)

    with caplog.at_level("INFO"):
        index_module.build_index(
            json_path=json_path, model=CountingModel(), client=client
        )

    assert "index up to date" in caplog.text


def test_different_hash_rebuilds_the_collection(tmp_path):
    json_path, collection, client = _completed(tmp_path, n=3)
    before = len(collection.batches)
    # Different embedded text: the vectors are no longer the answer.
    data = json.loads(json_path.read_text(encoding="utf-8"))
    data[1]["description"] = "abstrak baru"
    json_path.write_text(json.dumps(data), encoding="utf-8")

    model = CountingModel()
    index_module.build_index(json_path=json_path, model=model, client=client)

    assert client.deleted == ingestion_settings.SETTINGS.collection_name
    assert model.calls  # embedded again
    assert [len(b["ids"]) for b in collection.batches[before:]] == [3]


def test_matching_hash_with_wrong_count_rebuilds(tmp_path):
    # The metadata says this corpus, but rows are missing: not the fast path.
    json_path, collection, client = _completed(tmp_path, n=4)
    missing_batch = collection.batches[-1]
    collection.delete(ids=missing_batch["ids"])
    collection.batches = collection.batches[:-1]  # one batch short
    before = len(collection.batches)
    assert collection.count() == 2

    model = CountingModel()
    index_module.build_index(json_path=json_path, model=model, client=client)

    assert client.deleted == ingestion_settings.SETTINGS.collection_name
    assert model.calls
    assert collection.batches[before:]


def test_missing_corpus_hash_falls_through(tmp_path):
    # Legacy collections predate `corpus_hash`; they rebuild, not crash.
    def drop_hash(collection):
        collection.metadata.pop("corpus_hash")

    json_path, _, client = _completed(tmp_path, n=3, mutate=drop_hash)
    index_module.build_index(json_path=json_path, model=FakeModel(), client=client)

    assert client.deleted == ingestion_settings.SETTINGS.collection_name


def test_collection_without_metadata_falls_through(tmp_path):
    # A collection created without any metadata has `.metadata is None`; reading
    # it as a dict must not raise, and must not be mistaken for a match.
    json_path, collection, client = _completed(tmp_path, n=3)
    collection.metadata = None
    model = CountingModel()

    total = index_module.build_index(
        json_path=json_path, model=model, client=client, temp_dir=tmp_path / "temp"
    )

    # The fake collection appends instead of replacing, so its row count grows;
    # what matters is that `None` metadata did not raise and was not a match.
    assert total > 0
    assert client.deleted == ingestion_settings.SETTINGS.collection_name
    assert model.calls  # rebuilt instead of taken as up to date


def test_up_to_date_clears_leftover_resume_state(tmp_path):
    # A crash while writing the marker can leave resume state behind even though
    # the collection already matches: the fast path must not keep it.
    json_path, _, client = _completed(tmp_path, n=3)
    temp = tmp_path / "temp"
    temp.mkdir(exist_ok=True)
    (temp / "index_state.json").write_text("{}", encoding="utf-8")
    (temp / "index_vectors.npy").write_bytes(b"")

    total = index_module.build_index(
        json_path=json_path, model=FakeModel(), client=client, temp_dir=temp
    )

    assert total == 3
    assert not (temp / "index_state.json").exists()
    assert not (temp / "index_vectors.npy").exists()


def test_fingerprint_ignores_metadata_that_is_not_embedded(tmp_path):
    # The whole point of hashing text rather than file bytes: `creators`,
    # `date` and `url` do not reach the model, so they must not invalidate it.
    base = [
        {
            "title": "Judul",
            "creators": ["A"],
            "description": "abstrak",
            "url": "http://x/1.pdf",
            "date": "2024",
        }
    ]
    other = [dict(base[0], creators=["B", "C"], date="1999", url="http://y/2.pdf")]

    def texts(records):
        return [f"{r['title']}. {r['description']}" for r in records]

    assert index_module._corpus_fingerprint(texts(base)) == index_module._corpus_fingerprint(
        texts(other)
    )


def test_fingerprint_tracks_order_and_separators():
    # Two strings that would concatenate to the same bytes must not collide.
    assert index_module._corpus_fingerprint(["ab", "c"]) != index_module._corpus_fingerprint(
        ["a", "bc"]
    )
    assert index_module._corpus_fingerprint(["a", "b"]) != index_module._corpus_fingerprint(
        ["b", "a"]
    )


def test_harvest_fresh_logs_the_discarded_journal(tmp_path, caplog):
    temp = tmp_path / "temp"
    temp.mkdir()
    (temp / "harvest.jsonl").write_text(
        json.dumps({"title": "x", "_identifier": "oai:1"}) + "\n"
        + json.dumps({"title": "y", "_identifier": "oai:2"}) + "\n",
        encoding="utf-8",
    )

    with caplog.at_level("INFO"):
        harvest_into(tmp_path, target=10, records=[], fresh=True)

    discarded = [
        record for record in caplog.records
        if record.getMessage() == "harvest journal discarded"
    ]
    assert discarded
    assert discarded[0].extra_data == {"records": 2}


def test_harvest_fresh_without_a_journal_is_silent(tmp_path, caplog):
    with caplog.at_level("INFO"):
        harvest_into(tmp_path, target=10, records=[], fresh=True)

    assert "harvest journal discarded" not in caplog.text


# ---------- device selection ----------
def test_up_to_date_does_not_resolve_a_device(tmp_path, monkeypatch):
    # The fast path must stay torch-free: resolving the device imports torch,
    # and a rerun over an unchanged corpus should not pay even that.
    json_path, _, client = _completed(tmp_path, n=3)

    def explode(*args, **kwargs):
        raise AssertionError("the up-to-date path must not resolve a device")

    monkeypatch.setattr(ingest, "resolve_device", explode)

    assert index_module.build_index(json_path=json_path, client=client) == 3


def test_build_index_loads_the_model_on_the_resolved_device(tmp_path, monkeypatch):
    json_path = _write_json(tmp_path)
    recorded = {}

    class RecordingTransformer:
        def __init__(self, name, device=None):
            recorded["name"] = name
            recorded["device"] = device

        def encode(self, documents, batch_size=64, show_progress_bar=False):
            return FakeEmbeddings([[1.0, 0.0] for _ in documents])

    monkeypatch.setattr(ingest, "resolve_device", lambda *a, **k: "cuda")
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=RecordingTransformer),
    )

    stats = {}
    total = index_module.build_index(
        json_path=json_path,
        client=CountingClient(),
        temp_dir=tmp_path / "temp",
        stats=stats,
    )

    assert total == 3
    assert recorded["device"] == "cuda"
    assert stats["device"] == "cuda"


def test_run_summary_records_the_device_it_used(tmp_path, monkeypatch):
    import dataclasses

    data_dir = tmp_path / "data"
    monkeypatch.setattr(
        ingestion_settings,
        "_current",
        dataclasses.replace(
            ingestion_settings.get(), ingest_json_path=str(data_dir / "d.json")
        ),
    )

    reporting._write_run_summary(
        status="ok",
        stage="index",
        started_at="2026-01-01T00:00:00+00:00",
        duration_s=1.0,
        counts={"documents": 3, "device": "cuda"},
    )
    # A no-op run loaded no model, so it has no device to name.
    reporting._write_run_summary(
        status="ok",
        stage="index",
        started_at="2026-01-02T00:00:00+00:00",
        duration_s=1.0,
        counts={"documents": 3},
    )

    first, second = [
        json.loads(line)
        for line in (data_dir / "history.json").read_text(encoding="utf-8").splitlines()
    ]
    assert first["device"] == "cuda"
    assert second["device"] is None


# ---------- ingest history metrics ----------
def _index_settings(tmp_path, monkeypatch, client, n=3):
    """A corpus, a fake Chroma client, and a fake model for `main --index`.

    `--index` calls `build_index` without a model, so without the stub it would
    load the real `SentenceTransformer` and download weights.
    """
    import dataclasses

    class FakeTransformer:
        def __init__(self, name, device=None):
            pass

        def encode(self, documents, batch_size=64, show_progress_bar=False):
            return FakeEmbeddings([[1.0, 0.0] for _ in documents])

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    json_path = _write_json(data_dir, n=n)
    monkeypatch.setattr(
        ingestion_settings,
        "_current",
        dataclasses.replace(
            ingestion_settings.get(),
            ingest_json_path=str(json_path),
            db_path=str(tmp_path / "vector_db"),
            temp_dir=str(data_dir / "temp"),
        ),
    )
    monkeypatch.setattr(ingest.chromadb, "PersistentClient", lambda path: client)
    # These tests are about the history counts: no weights, and no torch import.
    monkeypatch.setattr(ingest, "resolve_device", lambda *a, **k: "cpu")
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=FakeTransformer),
    )
    return json_path, data_dir


def test_index_run_records_how_many_rows_it_added(tmp_path, monkeypatch):
    _, data_dir = _index_settings(tmp_path, monkeypatch, FakeClient())

    assert ingest.main(["--index"]) == 0

    entry = json.loads((data_dir / "history.json").read_text(encoding="utf-8"))
    # `documents_indexed` is the collection size; `documents_added` is what this
    # run inserted into it.
    assert entry["documents_indexed"] == 3
    assert entry["documents_added"] == 3


def test_up_to_date_index_run_records_zero_added(tmp_path, monkeypatch):
    _, data_dir = _index_settings(tmp_path, monkeypatch, FakeClient())

    assert ingest.main(["--index"]) == 0
    assert ingest.main(["--index"]) == 0

    first, second = [
        json.loads(line)
        for line in (data_dir / "history.json").read_text(encoding="utf-8").splitlines()
    ]
    assert first["documents_added"] == 3
    # The second run lands on the same total without inserting anything.
    assert second["documents_indexed"] == 3
    assert second["documents_added"] == 0


def test_build_index_records_the_device_that_created_the_collection(
    tmp_path, monkeypatch
):
    json_path = _write_json(tmp_path)

    class RecordingTransformer:
        def __init__(self, name, device=None):
            pass

        def encode(self, documents, batch_size=64, show_progress_bar=False):
            return FakeEmbeddings([[1.0, 0.0] for _ in documents])

    monkeypatch.setattr(ingest, "resolve_device", lambda *a, **k: "cuda")
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=RecordingTransformer),
    )

    client = CountingClient()
    index_module.build_index(
        json_path=json_path, client=client, temp_dir=tmp_path / "temp"
    )

    assert client.created_metadata["build_device"] == "cuda"


def test_build_index_with_a_passed_in_model_omits_build_device(tmp_path):
    # `device` is only bound when the build loads the model, so this path used to
    # be a NameError waiting to happen; it must simply leave the key out.
    json_path = _write_json(tmp_path)
    client = CountingClient()

    total = index_module.build_index(
        json_path=json_path,
        model=FakeModel(),
        client=client,
        temp_dir=tmp_path / "temp",
    )

    assert total == 3
    assert "build_device" not in client.created_metadata


def test_upsert_index_reports_the_rows_it_inserted(tmp_path):
    json_path = _write_json(tmp_path, n=2)
    client = FakeClient()
    index_module.build_index(json_path=json_path, model=FakeModel(), client=client)

    data = json.loads(json_path.read_text(encoding="utf-8"))
    data.append({
        "title": "Judul baru",
        "creators": ["C"],
        "description": "abstrak baru",
        "url": "http://x/new.pdf",
        "date": "2026",
        "oai_identifier": "oai:test:new",
        "oai_datestamp": "2026-11-29",
    })
    json_path.write_text(json.dumps(data), encoding="utf-8")

    stats = {}
    index_module.upsert_index(
        json_path=json_path, model=FakeModel(), client=client, stats=stats
    )

    assert stats["updated"] == 1
    assert stats["added"] == 1


def test_upsert_index_unchanged_corpus_reports_nothing_added(tmp_path):
    json_path = _write_json(tmp_path, n=2)
    client = FakeClient()
    index_module.build_index(json_path=json_path, model=FakeModel(), client=client)

    stats = {}
    index_module.upsert_index(
        json_path=json_path, model=FakeModel(), client=client, stats=stats
    )

    assert stats["unchanged"] == 2
    assert stats["added"] == 0


def test_upsert_index_metadata_only_change_reports_nothing_added(tmp_path):
    json_path = _write_json(tmp_path, n=1)
    client = FakeClient()
    index_module.build_index(json_path=json_path, model=FakeModel(), client=client)

    data = json.loads(json_path.read_text(encoding="utf-8"))
    data[0]["creators"] = ["Author Baru"]
    json_path.write_text(json.dumps(data), encoding="utf-8")

    stats = {}
    index_module.upsert_index(
        json_path=json_path, model=FakeModel(), client=client, stats=stats
    )

    # It updated an existing row; it inserted none.
    assert stats["metadata_updated"] == 1
    assert stats["added"] == 0


# ---------- `python -m` module resolution ----------
def test_journal_write_resolves_the_module_under_main(tmp_path):
    # The CLI registers the ingest module as `__main__`, never under its package
    # name; every other test reaches it through `from ingestion import ingest`,
    # so the suite never saw the `KeyError` this guards. A subprocess is needed
    # because this process already has `ingestion.ingest` in `sys.modules`, and
    # deleting it here would break the rest of the run.
    #
    # Two lookups go through `__main__`, and this one run has to prove both:
    # `journal._write` and `index._ingest_module()`. Each is read from disk, not
    # from a call log, so a module that resolves but writes the wrong path still
    # fails.
    document = {
        "title": "Judul",
        "description": "Abstrak",
        "creators": ["Penulis"],
        "url": "https://example.test/1",
        "oai_identifier": "oai:probe:1",
        "oai_datestamp": "2026-01-01T00:00:00Z",
    }
    data_path = tmp_path / "documents.json"
    data_path.write_text(json.dumps([document]), encoding="utf-8")
    db_path = tmp_path / "vector_db"
    temp_dir = tmp_path / "temp"
    journal_path = temp_dir / "harvest.jsonl"
    state_path = temp_dir / "index_state.json"
    script = (
        "import json, sys, types\n"
        "import ingestion.index as index\n"
        "import ingestion.journal as journal\n"
        "sys.modules.pop('ingestion.ingest', None)\n"
        "STORED = []\n"
        "class Model:\n"
        "    def encode(self, texts, **kwargs):\n"
        "        import numpy\n"
        "        return numpy.ones((len(texts), 3), dtype='float32')\n"
        "class Collection:\n"
        "    metadata = None\n"
        "    def get(self, **kwargs):\n"
        "        return {'ids': []}\n"
        "    def count(self):\n"
        "        return 1\n"
        "    def add(self, **kwargs):\n"
        "        STORED.extend(kwargs['ids'])\n"
        "class Client:\n"
        "    def get_collection(self, name):\n"
        "        return Collection()\n"
        "    def get_or_create_collection(self, name, metadata=None):\n"
        "        return Collection()\n"
        "    def delete_collection(self, name):\n"
        "        pass\n"
        # The shape `python -m ingestion.ingest` leaves behind: the module under
        # `__main__`, the only names the two lookups need.
        "main = types.ModuleType('__main__')\n"
        "main._atomic_write = journal._atomic_write\n"
        "main.chromadb = types.SimpleNamespace(\n"
        "    PersistentClient=lambda **kwargs: Client(),\n"
        ")\n"
        "sys.modules['__main__'] = main\n"
        # 1. `journal._write` -- the harvest journal snapshot is a real write.
        "journal._write_harvest_journal_snapshot(\n"
        f"    [{{'oai_identifier': 'oai:probe:1', 'title': 'Judul'}}], {str(temp_dir)!r},\n"
        ")\n"
        # 2. `index._ingest_module()` -- `build_index` touches it first at
        #    line 428; the run then writes the resume state through
        #    `journal._write`, so the file on disk proves both sites ran.
        "index.build_index(\n"
        f"    json_path={str(data_path)!r}, db_path={str(db_path)!r},\n"
        "    model=Model(), client=Client(), fresh=True,\n"
        f"    temp_dir={str(temp_dir)!r},\n"
        ")\n"
        "print(json.dumps(STORED))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert journal_path.read_text(encoding="utf-8") == json.dumps(
        {"oai_identifier": "oai:probe:1", "title": "Judul", "_identifier": "oai:probe:1"},
        ensure_ascii=False,
    ) + "\n"
    stored = json.loads(result.stdout)
    assert len(stored) == 1 and stored[0].startswith("record_")


def test_cli_entry_point_runs_under_python_dash_m():
    # The bug survived six refactor branches because no test ran the command the
    # way an operator does. Every other test imports `ingestion.ingest`, which
    # registers it under the package name. `python -m` registers it as `__main__`
    # and never under the package name, and `journal._write` and
    # `index._ingest_module()` both need that fallback. Only a real subprocess
    # reproduces the registration.
    #
    # The run is done in-process with `runpy._run_module_as_main`, the same helper
    # CPython's `-m` invokes, so `__main__` is the ingest module itself and
    # `ingestion.ingest` is absent from `sys.modules` -- exactly the shape that
    # broke. `runpy.run_module` is not used: it does not register the module under
    # `__main__` at all unless `alter_sys=True`, so it cannot reproduce `-m`
    # registration either way. `--help` would also pass without
    # the fallback, because argparse exits before any stage touches it; the two
    # lookups are the load-bearing part, exercised below without network, Chroma
    # or the model.
    script = (
        "import sys, types, tempfile, pathlib, shutil, runpy\n"
        "sys.argv = ['ingestion.ingest']\n"
        "try:\n"
        "    runpy._run_module_as_main('ingestion.ingest', alter_argv=False)\n"
        "except SystemExit:\n"
        "    pass\n"
        "assert 'ingestion.ingest' not in sys.modules\n"
        "# Precondition for the lookups below: registered as `__main__` only.\n"
        "from ingestion import journal, index\n"
        "tmpdir = pathlib.Path(tempfile.mkdtemp())\n"
        "try:\n"
        "    path = tmpdir / 'probe.json'\n"
        "    journal._write(path, 'hi')\n"
        "    assert path.read_text() == 'hi'\n"
        "    fake = types.ModuleType('ingestion.ingest')\n"
        "    sys.modules['ingestion.ingest'] = fake\n"
        "    assert index._ingest_module() is fake\n"
        "    del sys.modules['ingestion.ingest']\n"
        "    assert index._ingest_module() is sys.modules['__main__']\n"
        "finally:\n"
        "    shutil.rmtree(tmpdir, ignore_errors=True)\n"
        "print('ok')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"

    # The command an operator runs must at least parse.
    help_result = subprocess.run(
        [sys.executable, "-m", "ingestion.ingest", "--help"],
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert help_result.returncode == 0, (
        f"stdout:\n{help_result.stdout}\nstderr:\n{help_result.stderr}"
    )

def test_ingest_module_lookup_names_the_entry_point_when_both_keys_miss(
    monkeypatch,
):
    # Both lookups can miss: a test process that imported `ingestion.index`
    # without importing `ingestion.ingest`, and a `__main__` that is the test
    # runner rather than the CLI. The old body returned `None`, so the first
    # caller failed with `AttributeError: 'NoneType' object has no attribute
    # 'chromadb'` several frames away, naming Chroma instead of the entry point.
    #
    # Patch the `sys` name inside `index` with a stub, not the real `dict.get`
    # or the real `sys.modules`: either would break every other import in this
    # process. The stub only has to reject the two keys `_ingest_module` reads.
    class MissingModules:
        def get(self, name, default=None):
            return None

    class StubSys:
        modules = MissingModules()

    monkeypatch.setattr(index_module, "sys", StubSys)

    with pytest.raises(RuntimeError) as excinfo:
        index_module._ingest_module()

    assert "python -m ingestion.ingest" in str(excinfo.value)

def test_journal_write_lookup_names_the_entry_point_when_both_keys_miss(
    monkeypatch, tmp_path
):
    # `_write` reads both of the same keys `_ingest_module` does, and both can
    # miss in the same ways. The old body returned `None`, so the write failed
    # with `AttributeError: 'NoneType' object has no attribute '_atomic_write'`
    # from inside the write path -- after the harvest had already done its work.
    #
    # Patch the `sys` name inside `journal` with a stub, not the real `dict.get`
    # or the real `sys.modules`: either would break every other import in this
    # process. The stub only has to reject the two keys `_write` reads.
    class MissingModules:
        def get(self, name, default=None):
            return None

    class StubSys:
        modules = MissingModules()

    monkeypatch.setattr(journal, "sys", StubSys)

    with pytest.raises(RuntimeError) as excinfo:
        journal._write(tmp_path / "probe.json", "x")

    assert "python -m ingestion.ingest" in str(excinfo.value)