import json

import pytest

from fakes import FakeRecord, make_metadata, write_documents
from ingestion import harvest as harvest_module
from ingestion import ingest, journal, paths, reporting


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
    stats: dict = {}
    items = harvest_into(tmp_path, target=10, records=records, stats=stats)

    assert len(items) == 1
    assert items[0]["title"] == "Layak"
    assert items[0]["date"] == "2024"
    assert items[0]["creators"] == ["A", "B"]
    assert json.loads(output.read_text(encoding="utf-8")) == items
    assert stats["skipped"] == 0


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
    records = [
        FakeRecord(make_metadata(f"J{i}", "a" * 60, url=f"http://x/{i}.pdf"))
        for i in range(10)
    ]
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


def test_harvest_skips_a_record_whose_metadata_raises(tmp_path, caplog):
    class RaisingMetadata:
        def __init__(self, identifier):
            self.header = type(
                "Header", (), {"identifier": identifier, "datestamp": "2026-11-28"}
            )()

        @property
        def metadata(self):
            raise RuntimeError("boom")

    records = [
        FakeRecord(make_metadata("Baik 1", "a" * 60), identifier="oai:good1"),
        RaisingMetadata("oai:bad"),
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
        "reason": "metadata: RuntimeError: boom",
    }


def test_harvest_journals_records_and_writes_output(tmp_path):
    records = [
        FakeRecord(make_metadata(f"J{i}", "a" * 60, url=f"http://x/{i}.pdf"))
        for i in range(3)
    ]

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


def test_harvest_refuses_an_unreadable_journal(tmp_path):
    documents = write_documents(
        tmp_path / "documents.json",
        [{
            "title": "Kept",
            "creators": ["A"],
            "description": "a" * 60,
            "url": "http://x/1.pdf",
            "date": "2024",
            "oai_identifier": "oai:test:kept",
            "oai_datestamp": "2026-11-20",
        }],
    )
    temp = tmp_path / "temp"
    (temp / "harvest.jsonl").mkdir(parents=True)
    # a directory: open("r") raises for any uid
    (temp / "harvest_state.json").write_text(
        json.dumps({"next_token": "offset=100", "scanned": 1}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="--fresh") as excinfo:
        harvest_into(tmp_path, output=documents, target=5, records=[])

    message = str(excinfo.value)
    assert str(temp / "harvest.jsonl") in message
    assert "smaller corpus" in message
    assert json.loads(documents.read_text(encoding="utf-8")) == [
        {
            "title": "Kept",
            "creators": ["A"],
            "description": "a" * 60,
            "url": "http://x/1.pdf",
            "date": "2024",
            "oai_identifier": "oai:test:kept",
            "oai_datestamp": "2026-11-20",
        }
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
    tmp_path, ingest_settings
):
    # A --sync that died after rewriting the journal but before rewriting
    # documents.json leaves the journal post-sync and the corpus pre-sync. The
    # journal now lists a record the sync had withdrawn, so resuming from it
    # would hand that record straight back to the corpus.
    settings = ingest_settings(
        ingest_json_path=str(tmp_path / "clean.json"),
        temp_dir=str(tmp_path / "temp"),
    )
    withdrawn = _corpus_item("Withdrawn", "oai:test:delete")
    write_documents(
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
    tmp_path, caplog, ingest_settings
):
    # An unreadable corpus rebuilds to an empty journal just like a corpus that
    # is genuinely empty, so the destructive case must be distinguishable in the
    # log: it discarded every record the journal held.
    settings = ingest_settings(
        ingest_json_path=str(tmp_path / "clean.json"),
        temp_dir=str(tmp_path / "temp"),
    )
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
        "stage": "harvest_journal_rebuild",
        "reason": "oai_sync_pending.json",
        "scanned": 2,
        "kept": 0,
        "dropped": {"corpus_unreadable": 2},
        "dropped_total": 2,
        "source_readable": False,
    }
    assert (
        warnings[0].extra_data["scanned"]
        == warnings[0].extra_data["kept"] + warnings[0].extra_data["dropped_total"]
    )

def test_harvest_ignoring_a_stale_journal_keeps_the_cursor(
    tmp_path, monkeypatch, ingest_settings
):
    # Refetching the list from the top is expensive, so the rebuild keeps the
    # cursor: only the journal is replaced, not the resume point.
    settings = ingest_settings(
        ingest_json_path=str(tmp_path / "clean.json"),
        temp_dir=str(tmp_path / "temp"),
    )
    withdrawn = _corpus_item("Withdrawn", "oai:test:delete")
    write_documents(tmp_path / "clean.json", [])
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


def test_harvest_still_resumes_when_no_sync_is_pending(tmp_path, ingest_settings):
    # Without a pending sync the journal is authoritative, so the resumed
    # record stays: nothing recorded that it was withdrawn.
    ingest_settings(
        ingest_json_path=str(tmp_path / "clean.json"),
        temp_dir=str(tmp_path / "temp"),
    )
    write_documents(tmp_path / "clean.json", [])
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


def test_journal_read_reports_the_lines_it_dropped(tmp_path, caplog):
    journal_path = tmp_path / "temp" / "harvest.jsonl"
    journal_path.parent.mkdir(parents=True)
    good = {
        "title": "Utuh",
        "creators": [],
        "description": "a" * 60,
        "url": "u",
        "date": "2024",
        "_identifier": "x1",
    }
    journal_path.write_text(
        json.dumps(good) + '\n{"title": "terpo', encoding="utf-8"
    )

    with caplog.at_level("INFO"):
        items, _ = journal._read_journal(journal_path)

    assert [item["title"] for item in items] == ["Utuh"]
    complete = next(
        record for record in caplog.records
        if record.getMessage() == "journal read complete"
    )
    assert complete.extra_data["scanned"] == 2
    assert complete.extra_data["kept"] == 1
    assert complete.extra_data["dropped"] == {"malformed_json": 1}
    assert complete.extra_data["dropped_total"] == 1

def test_atomic_write_fsyncs_the_directory(tmp_path, monkeypatch):
    seen = []
    original = journal._fsync_directory

    def record(directory):
        seen.append(directory)
        return original(directory)

    monkeypatch.setattr(journal, "_fsync_directory", record)
    sub = tmp_path / "sub"
    sub.mkdir()

    journal._atomic_write(sub / "file.txt", "x")

    assert seen == [sub]
    assert (sub / "file.txt").read_text(encoding="utf-8") == "x"
    assert journal._fsync_directory(tmp_path / "does-not-exist") is None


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


def test_harvest_commits_the_cursor_at_each_page_boundary(tmp_path, monkeypatch):
    # The cursor advances per page, not only at the end: that is what makes an
    # interrupted run resume instead of re-fetching the whole corpus.
    stream = FakePagedStream([paged("A", 2), paged("B", 2), paged("C", 2)])

    seen = []
    original = ingest._atomic_write

    def spy(path, text):
        if path.name == "harvest_state.json":
            seen.append(json.loads(text))
        original(path, text)

    monkeypatch.setattr(ingest, "_atomic_write", spy)
    harvest_into(tmp_path, target=100, records=stream)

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
        def __init__(self, endpoint, **kwargs):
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
        def __init__(self, endpoint, **kwargs):
            pass

        def ListRecords(self, **params):
            asked.update(params)
            return iter([FakeRecord(make_metadata("Z", "a" * 60), identifier="oai:z")])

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

    assert harvest_module.settings.get().oai_request_timeout_seconds == 60
    assert (
        recorded["kwargs"]["timeout"]
        == harvest_module.settings.get().oai_request_timeout_seconds
    )

def test_harvest_accepts_a_custom_progress_interval(tmp_path):
    records = [
        FakeRecord(make_metadata(f"J{i}", "a" * 60, url=f"http://x/{i}.pdf"))
        for i in range(5)
    ]
    items = harvest_into(
        tmp_path,
        target=10,
        records=records,
        progress_interval_seconds=2,
    )
    assert len(items) == 5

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
    assert discarded[0].extra_data == {
        "stage": "harvest_journal_reset",
        "scanned": 2,
        "kept": 0,
        "dropped": {"fresh_reset": 2},
        "dropped_total": 2,
    }
    assert (
        discarded[0].extra_data["scanned"]
        == discarded[0].extra_data["kept"] + discarded[0].extra_data["dropped_total"]
    )

def test_harvest_fresh_without_a_journal_is_silent(tmp_path, caplog):
    with caplog.at_level("INFO"):
        harvest_into(tmp_path, target=10, records=[], fresh=True)

    assert "harvest journal discarded" not in caplog.text



# ---------- progress, journal accounting, and ingestion observability ----------

def test_harvest_final_counts_reconcile_every_drop_reason(tmp_path, caplog):
    records = [
        object(),  # deleted: no metadata
        FakeRecord(make_metadata("Penilaian Sejawat", "a" * 100)),
        FakeRecord(make_metadata("Kept", "a" * 60), identifier="oai:kept"),
        FakeRecord(make_metadata("Duplicate", "a" * 60), identifier="oai:kept"),
    ]
    stats = {}
    with caplog.at_level("INFO"):
        items = harvest_into(tmp_path, target=10, records=records, stats=stats)

    complete = next(
        record for record in caplog.records
        if record.getMessage() == "harvest complete"
    )
    data = complete.extra_data
    assert data["scanned"] == 4
    assert data["kept"] == len(items) == 1
    assert data["dropped"] == {"deleted": 1, "unsuitable": 1, "duplicate": 1}
    assert data["dropped_total"] == 3
    assert data["scanned"] == data["kept"] + data["dropped_total"]
    assert stats["dropped"] == data["dropped"]

def test_harvest_progress_is_time_based_and_checks_rejected_records(tmp_path, monkeypatch, caplog):
    ticks = iter([0.0, 1.1, 2.2, 3.3])
    monkeypatch.setattr(reporting.time, "monotonic", lambda: next(ticks))
    records = [
        FakeRecord(make_metadata("Penilaian Sejawat", "a" * 100)),
        FakeRecord(make_metadata("Kept", "a" * 60)),
        FakeRecord(make_metadata("Penilaian Sejawat", "b" * 100)),
    ]
    with caplog.at_level("INFO"):
        harvest_into(tmp_path, target=10, records=records, progress_interval_seconds=1)

    lines = [
        record for record in caplog.records
        if record.getMessage() == "harvest progress"
    ]
    assert len(lines) >= 2

def test_harvest_resume_reconciles_journal_written_ahead_of_checkpoint(tmp_path, caplog):
    # The page journal is fsynced before harvest_state.json is updated. Simulate
    # a crash between those writes: the journal has two persisted records while
    # the checkpoint still remembers only the prior one.
    first = [
        _corpus_item("A", "oai:A"),
        _corpus_item("B", "oai:B"),
    ]
    _write_journal_lines(tmp_path / "temp", first)
    state_path = paths.harvest_paths(tmp_path / "temp")["state"]
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"valid": 1, "scanned": 1, "next_token": None, "dropped": {}}),
        encoding="utf-8",
    )

    replay = [
        FakeRecord(make_metadata("A", "a" * 60), identifier="oai:A"),
        FakeRecord(make_metadata("B", "b" * 60), identifier="oai:B"),
        FakeRecord(make_metadata("C", "c" * 60), identifier="oai:C"),
    ]
    with caplog.at_level("INFO"):
        items = harvest_into(tmp_path, target=3, records=replay)

    complete = next(
        record for record in caplog.records
        if record.getMessage() == "harvest complete"
    )
    data = complete.extra_data
    assert [item["oai_identifier"] for item in items] == ["oai:A", "oai:B", "oai:C"]
    assert data["scanned"] == 5
    assert data["kept"] == 3
    assert data["dropped"] == {"duplicate": 2}
    assert data["dropped_total"] == 2
    assert data["scanned"] == data["kept"] + data["dropped_total"]

def test_journal_read_accounts_for_malformed_invalid_and_duplicate_records(
    tmp_path, caplog
):
    journal_path = tmp_path / "harvest.jsonl"
    first = {"_identifier": "oai:test:one", "title": "First"}
    duplicate = {"_identifier": "oai:test:one", "title": "Duplicate"}
    journal_path.write_text(
        chr(10).join([
            json.dumps(first),
            json.dumps(duplicate),
            "{malformed",
            "null",
            "",
        ]),
        encoding="utf-8",
    )

    with caplog.at_level("INFO"):
        items, seen = journal._read_journal(journal_path)

    complete = next(
        record for record in caplog.records
        if record.getMessage() == "journal read complete"
    )
    data = complete.extra_data
    assert len(items) == 1
    assert seen == {"oai:test:one"}
    assert data["scanned"] == 4
    assert data["kept"] == 1
    assert data["dropped"] == {
        "duplicate": 1,
        "malformed_json": 1,
        "invalid_entry": 1,
    }
    assert data["dropped_total"] == 3
    assert data["scanned"] == data["kept"] + data["dropped_total"]

def test_journal_rebuild_accounts_for_invalid_missing_and_duplicate_records(
    tmp_path, caplog
):
    output = tmp_path / "documents.json"
    journal_path = tmp_path / "harvest.jsonl"
    valid = _corpus_item("First", "oai:test:one")
    duplicate = _corpus_item("Duplicate", "oai:test:one")
    output.write_text(
        json.dumps([valid, {"title": "No OAI ID"}, "not a record", duplicate]),
        encoding="utf-8",
    )

    with caplog.at_level("INFO"):
        written, discarded, readable = harvest_module._rebuild_journal_from_corpus(
            output, journal_path
        )

    complete = next(
        record for record in caplog.records
        if record.getMessage() == "harvest journal rebuild complete"
    )
    data = complete.extra_data
    assert readable is True
    assert written == 1
    assert discarded == 0
    assert data["scanned"] == 4
    assert data["kept"] == 1
    assert data["dropped"] == {
        "missing_identifier": 1,
        "invalid_entry": 1,
        "duplicate": 1,
    }
    assert data["dropped_total"] == 3
    assert data["scanned"] == data["kept"] + data["dropped_total"]
    rebuilt, _ = journal._read_journal(journal_path)
    assert len(rebuilt) == 1
    assert rebuilt[0]["oai_identifier"] == "oai:test:one"

def test_unreadable_corpus_accounts_for_every_discarded_journal_record(
    tmp_path, caplog
):
    output = tmp_path / "documents.json"
    journal_path = tmp_path / "harvest.jsonl"
    existing = {"_identifier": "oai:test:one", "title": "Existing"}
    journal_path.write_text(
        json.dumps(existing) + chr(10) + "{malformed" + chr(10),
        encoding="utf-8",
    )
    output.write_text("{not-json", encoding="utf-8")

    with caplog.at_level("WARNING"):
        written, discarded, readable = harvest_module._rebuild_journal_from_corpus(
            output, journal_path
        )

    warning = next(
        record for record in caplog.records
        if record.getMessage() == "harvest journal discarded, corpus unreadable"
    )
    data = warning.extra_data
    assert readable is False
    assert written == 0
    assert discarded == 1
    assert data["scanned"] == 2
    assert data["kept"] == 0
    assert data["dropped"] == {
        "corpus_unreadable": 1,
        "malformed_json": 1,
    }
    assert data["dropped_total"] == 2
    assert data["scanned"] == data["kept"] + data["dropped_total"]
    assert journal_path.read_text(encoding="utf-8") == ""

def test_progress_reporter_heartbeat_runs_during_a_blocked_iterator(caplog):
    import logging
    from threading import Event

    progress = reporting.ProgressReporter(
        "test", total=10, interval_s=0.1, message="blocked iterator progress"
    )
    second_heartbeat = Event()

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

def test_journal_replacement_accounts_for_old_records_absent_from_corpus(
    tmp_path, caplog
):
    output = tmp_path / "documents.json"
    journal_path = tmp_path / "harvest.jsonl"
    old_journal = [
        {"_identifier": "oai:test:kept", "title": "Old version"},
        {"_identifier": "oai:test:withdrawn", "title": "Withdrawn"},
        {"title": "No stable ID"},
    ]
    journal_path.write_text(
        chr(10).join(json.dumps(item) for item in old_journal) + chr(10),
        encoding="utf-8",
    )
    output.write_text(
        json.dumps([_corpus_item("Current version", "oai:test:kept")]),
        encoding="utf-8",
    )

    with caplog.at_level("INFO"):
        harvest_module._rebuild_journal_from_corpus(output, journal_path)

    replacement = next(
        record for record in caplog.records
        if record.getMessage() == "harvest journal replacement complete"
    )
    data = replacement.extra_data
    assert data["scanned"] == 3
    assert data["kept"] == 1
    assert data["dropped"] == {
        "absent_from_corpus": 1,
        "missing_identity": 1,
    }
    assert data["dropped_total"] == 2
    assert data["scanned"] == data["kept"] + data["dropped_total"]

def test_harvest_drops_records_without_effective_identity_and_deduplicates_urls(tmp_path, caplog):
    records = [
        FakeRecord(make_metadata("URL-only", "a" * 60, url="http://x/shared.pdf")),
        FakeRecord(make_metadata("Duplicate URL", "b" * 60, url="http://x/shared.pdf")),
        FakeRecord(make_metadata("No identity", "c" * 60, url="")),
    ]
    stats = {}
    with caplog.at_level("INFO"):
        items = harvest_into(tmp_path, target=10, records=records, stats=stats)
    assert len(items) == 1
    assert items[0]["oai_identifier"] == ""
    assert stats["dropped"] == {"duplicate": 1, "missing_identity": 1}
    assert stats["scanned"] == stats["kept"] + stats["dropped_total"]

def test_harvest_resume_percent_never_exceeds_100(tmp_path, caplog):
    existing = [_corpus_item(f"Record {i}", f"oai:test:{i}") for i in range(3)]
    _write_journal_lines(tmp_path / "temp", existing)
    with caplog.at_level("INFO"):
        result = harvest_into(tmp_path, target=2, records=[])
    resume = next(record for record in caplog.records if record.getMessage() == "harvest resume")
    assert len(result) == 3
    assert resume.extra_data["percent"] == 100.0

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
    monkeypatch.setattr(harvest_module, "_default_records", blocked_default_records)
    try:
        with caplog.at_level("INFO"):
            harvest_into(tmp_path, target=1, progress_interval_seconds=0.1)
    finally:
        logger.removeHandler(handler)

def test_url_fallback_identity_survives_journal_round_trip(tmp_path):
    record = FakeRecord(make_metadata("URL-only", "a" * 60, url="http://x/only.pdf"))
    items = harvest_into(tmp_path, target=1, records=[record])
    restored, seen = journal._read_journal(paths.harvest_paths(tmp_path / "temp")["journal"])
    assert len(restored) == 1
    assert restored[0]["oai_identifier"] == ""
    assert seen == {"url:http://x/only.pdf"}

def test_journal_read_drops_records_without_any_identity(tmp_path, caplog):
    journal_path = tmp_path / "harvest.jsonl"
    journal_path.write_text(
        json.dumps({"title": "No identity"}) + chr(10)
        + json.dumps({"title": "URL fallback", "url": "https://example.test/a.pdf"})
        + chr(10),
        encoding="utf-8",
    )

    with caplog.at_level("INFO"):
        items, seen = journal._read_journal(journal_path)

    complete = next(
        record for record in caplog.records
        if record.getMessage() == "journal read complete"
    )
    assert len(items) == 1
    assert items[0]["title"] == "URL fallback"
    assert seen == {"url:https://example.test/a.pdf"}
    assert complete.extra_data["scanned"] == 2
    assert complete.extra_data["kept"] == 1
    assert complete.extra_data["dropped"] == {"missing_identity": 1}
    assert complete.extra_data["dropped_total"] == 1
