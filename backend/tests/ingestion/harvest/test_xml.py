"""OAI page bytes: U+FFFE repair and the response's cursor."""

import json

from ingestion.harvest import xml
from ingestion.support import durable
from tests.ingestion.harvest.harvest_helpers import (
    harvest_into,
    record,
)
from tests.support.fakes import FakeRecord, make_metadata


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


# ---------- OAI page boundaries --------------------------------------------
class FakeRequest:
    def __init__(self, token):
        self.attrib = {"resumptionToken": token} if token else {}


class FakePageXML:
    """The parts of an OAI-PMH 2.0 response the harvester reads."""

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
