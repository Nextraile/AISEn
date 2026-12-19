"""Tests for `ingestion.index.ids`: stable IDs, the payload, the fingerprint."""

import json

import pytest

from ingestion.index import build, ids
from tests.support.index_fakes import (
    FakeClient,
    FakeModel,
    RecordingModel,
    _refined,
    _write_json,
)


def test_record_id_requires_a_stable_identity():
    with pytest.raises(ValueError, match="no OAI identifier or document URL"):
        ids._record_id({})

    oai_id = ids._record_id({"oai_identifier": "oai:test:1"})
    url_id = ids._record_id({"url": "https://example.org/paper.pdf"})
    assert oai_id != url_id
    assert oai_id == ids._record_id(
        {"oai_identifier": "oai:test:1", "url": "https://example.org/other.pdf"}
    )


def test_build_index_rejects_records_without_stable_identity(tmp_path):
    json_path = tmp_path / "refined.json"
    json_path.write_text(
        json.dumps([_refined("No identity", "abstract", creators=[], url="", date="2024")]),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="no OAI identifier or document URL"):
        build.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=FakeClient(), backup=False
        )


def test_build_index_uses_stable_oai_ids(tmp_path):
    json_path = _write_json(tmp_path, n=2)
    client = FakeClient()
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)

    stored = list(client.collection.records)
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert stored == [
        ids._record_id(item) for item in data
    ]
    assert all(record_id.startswith("record_") for record_id in stored)
    assert (
        client.collection.records[stored[0]]["metadata"]["oai_identifier"]
        == "oai:test:0"
    )


def test_index_payload_joins_dublin_core_like_creators():
    # Chroma metadata values must be scalars; the five stage-3 lists are joined
    # with the same ", " `creators` already uses, never stored as lists.
    item = _refined(
        "Judul",
        "Abstrak",
        dc_type=["Article"],
        dc_subject=["Teknik", "Air"],
        dc_language=["id"],
        dc_publisher=["Undip"],
        sets=["undip:article"],
    )
    _, metadata = ids._index_payload(item)
    assert metadata["dc_type"] == "Article"
    assert metadata["dc_subject"] == "Teknik, Air"
    assert metadata["dc_language"] == "id"
    assert metadata["dc_publisher"] == "Undip"
    assert metadata["sets"] == "undip:article"


def test_index_payload_absent_dublin_core_becomes_empty_strings():
    _, metadata = ids._index_payload(_refined("Judul", "Abstrak"))
    for key in ("dc_type", "dc_subject", "dc_language", "dc_publisher", "sets"):
        assert metadata[key] == ""


def test_dublin_core_metadata_changes_record_hash_not_content_hash():
    # Metadata-only: the five fields must move `record_hash` (so --upsert
    # refreshes the row) and leave `content_hash` alone (so nothing re-embeds).
    bare = _refined("Judul", "Abstrak")
    enriched = _refined(
        "Judul",
        "Abstrak",
        dc_type=["Article"],
        dc_subject=["Teknik"],
        dc_language=["id"],
        dc_publisher=["Undip"],
        sets=["undip:article"],
    )
    document_a, before = ids._index_payload(bare)
    document_b, after = ids._index_payload(enriched)
    assert document_a == document_b
    assert before["content_hash"] == after["content_hash"]
    assert before["record_hash"] != after["record_hash"]


def test_index_payload_embeds_the_normalized_pair(tmp_path):
    # The separator is the one production already used for
    # `"{title}. {description}"` -- ". " -- and the normalized pair replaces the
    # original pair in the embedded text only.
    item = _refined(
        "Judul Asli",
        "Abstrak asli.",
        title_normalized="judul asli",
        description_normalized="abstrak bersih",
    )
    document, metadata = ids._index_payload(item)
    assert document == "judul asli. abstrak bersih"
    assert ". " in document
    # Display and citation keep the source text.
    assert metadata["title"] == "Judul Asli"
    assert metadata["description"] == "Abstrak asli."


def test_index_payload_requires_the_normalized_title():
    # No fallback: a missing `title_normalized` means the corpus is malformed,
    # and embedding the original title would be the very bug this stage fixes.
    item = _refined("Judul Asli", "Abstrak asli.", oai_identifier="oai:test:missing")
    del item["title_normalized"]
    with pytest.raises(ValueError) as caught:
        ids._index_payload(item)
    message = str(caught.value)
    assert "title_normalized" in message
    assert "oai:test:missing" in message
    assert "--filter" in message


def test_index_payload_requires_the_normalized_description():
    item = _refined("Judul Asli", "Abstrak asli.", oai_identifier="oai:test:missing")
    del item["description_normalized"]
    with pytest.raises(ValueError) as caught:
        ids._index_payload(item)
    message = str(caught.value)
    assert "description_normalized" in message
    assert "oai:test:missing" in message


def test_build_index_fails_loudly_on_a_corpus_without_normalized_fields(tmp_path):
    # The error must reach the caller, not be swallowed into a silent embed.
    json_path = tmp_path / "refined.json"
    item = _refined(
        "Judul Asli",
        "Abstrak asli.",
        url="http://x/1.pdf",
        date="2024",
        oai_identifier="oai:test:malformed",
    )
    del item["title_normalized"]
    json_path.write_text(json.dumps([item]), encoding="utf-8")

    with pytest.raises(ValueError, match="oai:test:malformed"):
        build.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=FakeClient(),
            backup=False,
        )


def test_build_index_feeds_the_encoder_the_normalized_text(tmp_path):
    json_path = tmp_path / "refined.json"
    json_path.write_text(json.dumps([_refined(
        "Judul Asli",
        "Abstrak asli.",
        title_normalized="judul asli",
        description_normalized="abstrak bersih",
        url="http://x/1.pdf",
        creators=["A"],
        date="2024",
    )]), encoding="utf-8")

    model = RecordingModel()
    client = FakeClient()
    build.build_index(
        json_path=json_path, model=model, client=client, backup=False
    )

    assert model.seen == ["judul asli. abstrak bersih"]
    stored = next(iter(client.collection.records.values()))
    assert stored["metadata"]["title"] == "Judul Asli"
    assert stored["metadata"]["description"] == "Abstrak asli."


def test_fingerprint_ignores_metadata_that_is_not_embedded(tmp_path):
    # The whole point of hashing text rather than file bytes: `creators`,
    # `date` and `url` do not reach the model, so they must not invalidate it.
    base = [
        _refined(
            "Judul",
            "abstrak",
            creators=["A"],
            url="http://x/1.pdf",
            date="2024",
        )
    ]
    other = [dict(base[0], creators=["B", "C"], date="1999", url="http://y/2.pdf")]

    def texts(records):
        return [ids._index_payload(r)[0] for r in records]

    assert ids._corpus_fingerprint(texts(base)) == ids._corpus_fingerprint(
        texts(other)
    )


def test_fingerprint_tracks_order_and_separators():
    # Two strings that would concatenate to the same bytes must not collide.
    assert ids._corpus_fingerprint(["ab", "c"]) != ids._corpus_fingerprint(
        ["a", "bc"]
    )
    assert ids._corpus_fingerprint(["a", "b"]) != ids._corpus_fingerprint(
        ["b", "a"]
    )
