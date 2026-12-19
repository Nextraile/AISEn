"""Stage 3 end-to-end: filter stage outputs and their invariants."""

import json

import pytest

from ingestion.filter import stage as filter_stage
from ingestion.harvest import records as harvest
from ingestion.normalize.stage import normalize
from ingestion.support import paths
from tests.support.filter_fixtures import (
    normalized_record,
    read_refined,
    read_verdicts,
    run_filter,
    write_normalized,
)


# ---------- helpers ---------------------------------------------------------
def harvested_line(
    *, identifier="oai:1", title="Judul", description="", creators=None,
    date=None, urls=None, relations=None, receipt_index=0, datestamp="2026-11-28",
    dc_type=None, dc_subject=None, dc_language=None, dc_publisher=None, sets=None,
):
    """One `harvested.jsonl` line, the shape stage 1 writes."""
    dc = {
        "title": [title] if title is not None else [],
        "creator": list(creators or []),
        "description": [description] if description is not None else [],
        "date": [date] if date is not None else [],
        "identifier": list(urls if urls is not None else ["https://example.org/1.pdf"]),
        "relation": list(relations or []),
        "type": list(dc_type or []),
        "subject": list(dc_subject or []),
        "language": list(dc_language or []),
        "publisher": list(dc_publisher or []),
    }
    return {
        "oai_identifier": identifier,
        "oai_datestamp": datestamp,
        "deleted": False,
        "sets": list(sets or []),
        "receipt_index": receipt_index,
        "page_sha256": "",
        "dc_sha256": "",
        "dc": dc,
    }


def write_harvested(temp_dir, records):
    path = paths.pipeline_paths(temp_dir).harvested
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )
    return path


def run_normalize(temp_dir, **kwargs):
    harvested = paths.pipeline_paths(temp_dir).harvested
    return normalize(harvested, temp_dir=temp_dir, **kwargs)


def sync_shaped_harvest(*, identifier="oai:1", later_deleted=False):
    """Two versions of one identifier, the shape `--sync` leaves in the harvest.

    Same `oai_identifier`, different abstract text, `receipt_index` 0 and 1, and
    `dc_sha256` computed by the harvester's own function so the fixture cannot
    drift from what stage 1 actually writes.
    """
    lines = []
    for receipt_index, description, deleted in (
        (0, "Abstract versi pertama yang sudah digantikan.", False),
        (1, "Abstract versi kedua yang menggantikan versi pertama.", later_deleted),
    ):
        line = harvested_line(
            identifier=identifier, description=description,
            receipt_index=receipt_index,
        )
        line["deleted"] = deleted
        line["dc_sha256"] = harvest._dc_sha256(line["dc"], deleted)
        lines.append(line)
    return lines


# ---------- stage 3: filter ------------------------------------------------
@pytest.mark.parametrize("state", ["absent", "placeholder"])
def test_absent_and_placeholder_abstracts_are_rejected(tmp_path, ingest_settings, state):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(tmp_path, [normalized_record(abstract_state=state)])

    stats = run_filter(tmp_path)

    assert stats["kept"] == 0
    verdict = read_verdicts(tmp_path)[0]
    expected = "no_abstract" if state == "absent" else "placeholder_abstract"
    assert verdict["reason"] == expected


def test_long_abstract_has_no_word_floor(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    long_text = " ".join(f"kata{i}" for i in range(400))
    write_normalized(
        tmp_path,
        [normalized_record(description=long_text, abstract_word_count=400)],
    )

    stats = run_filter(tmp_path)

    assert stats["kept"] == 1
    element = read_refined(tmp_path)[0]
    # Recorded, never rejecting.
    assert element["abstract_word_count"] == 400


def test_superseded_rule_end_to_end_keeps_only_the_later_version(
    tmp_path, ingest_settings
):
    # Stage 2's real output is what stage 3 sees: no hand-written normalized.jsonl.
    ingest_settings(temp_dir=str(tmp_path))
    write_harvested(tmp_path, sync_shaped_harvest())

    run_normalize(tmp_path)
    stats = run_filter(tmp_path)

    verdicts = read_verdicts(tmp_path)
    assert [v["reason"] for v in verdicts] == ["superseded", None]
    assert stats["kept"] == 1
    refined = read_refined(tmp_path)
    assert len(refined) == 1
    assert refined[0]["receipt_index"] == 1
    assert refined[0]["description"] == (
        "Abstract versi kedua yang menggantikan versi pertama."
    )
    assert stats["kept"] + stats["dropped_total"] == stats["scanned"]
    assert stats["dropped"]["superseded"] == 1


def test_newer_tombstone_supersedes_live_version_end_to_end(
    tmp_path, ingest_settings
):
    # Ladder order is load-bearing here: `superseded` is decided before
    # `deleted`, so the stale live version is superseded and the tombstone is
    # what falls through to `deleted`. Nothing is kept.
    ingest_settings(temp_dir=str(tmp_path))
    write_harvested(tmp_path, sync_shaped_harvest(later_deleted=True))

    run_normalize(tmp_path)
    stats = run_filter(tmp_path)

    verdicts = read_verdicts(tmp_path)
    assert [v["reason"] for v in verdicts] == ["superseded", "deleted"]
    assert stats["kept"] == 0
    assert read_refined(tmp_path) == []
    assert stats["kept"] + stats["dropped_total"] == stats["scanned"]
    assert stats["dropped"]["superseded"] == 1
    assert stats["dropped"]["deleted"] == 1


def test_observed_reason_set_equals_the_six_named_reasons(
    tmp_path, ingest_settings
):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:1", receipt_index=1),
            normalized_record(identifier="oai:2", deleted=True),
            normalized_record(identifier="", url="", receipt_index=2),
            normalized_record(identifier="oai:3", title="penilaian sejawat"),
            normalized_record(identifier="oai:4", abstract_state="absent"),
            normalized_record(identifier="oai:5", abstract_state="placeholder"),
        ],
    )

    run_filter(tmp_path)

    observed = {verdict["reason"] for verdict in read_verdicts(tmp_path)}
    assert observed - {None} == {
        "superseded", "deleted", "missing_identity", "administrative",
        "no_abstract", "placeholder_abstract",
    }
    # One kept record: the first `oai:1` line is superseded by the second.
    assert None in observed


def test_later_tombstone_supersedes_earlier_live_record(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0, deleted=False),
            normalized_record(identifier="oai:1", receipt_index=1, deleted=True),
        ],
    )

    run_filter(tmp_path)

    assert [v["reason"] for v in read_verdicts(tmp_path)] == ["superseded", "deleted"]


def test_live_record_after_tombstone_is_promoted(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0, deleted=True),
            normalized_record(identifier="oai:1", receipt_index=1, deleted=False),
        ],
    )

    run_filter(tmp_path)

    assert [v["reason"] for v in read_verdicts(tmp_path)] == ["superseded", None]


def test_a_string_receipt_index_is_not_treated_as_superseded(
    tmp_path, ingest_settings
):
    # The only line in the corpus is also the newest version, so it must be
    # kept: comparing the raw string "7" against the stored int 7 rejected it.
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [normalized_record(identifier="oai:1", receipt_index="7")],
    )

    stats = run_filter(tmp_path)

    assert stats["kept"] == 1
    assert stats["dropped"] == {}


def test_a_receipt_index_tie_is_refused(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=4),
            normalized_record(identifier="oai:1", receipt_index=4),
        ],
    )

    with pytest.raises(ValueError) as caught:
        run_filter(tmp_path)

    message = str(caught.value)
    assert "oai:1" in message
    assert "receipt_index 4" in message


def test_same_datestamp_later_receipt_index_wins(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=3),
            normalized_record(identifier="oai:1", receipt_index=9),
        ],
    )

    run_filter(tmp_path)

    assert [v["reason"] for v in read_verdicts(tmp_path)] == ["superseded", None]


def test_empty_identifiers_with_different_urls_both_survive(
    tmp_path, ingest_settings
):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="", url="https://a.test/x", receipt_index=0),
            normalized_record(identifier="", url="https://b.test/y", receipt_index=1),
        ],
    )

    stats = run_filter(tmp_path)

    assert stats["kept"] == 2
    assert [v["reason"] for v in read_verdicts(tmp_path)] == [None, None]


def test_same_empty_identifier_and_url_collapse_later_wins(
    tmp_path, ingest_settings
):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="", url="https://a.test/x", receipt_index=0),
            normalized_record(identifier="", url="https://a.test/x", receipt_index=1),
        ],
    )

    run_filter(tmp_path)

    assert [v["reason"] for v in read_verdicts(tmp_path)] == ["superseded", None]


def test_two_passes_reconcile(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1, abstract_state="absent"),
            normalized_record(identifier="oai:3", receipt_index=2),
            normalized_record(identifier="", url="", receipt_index=3),
        ],
    )

    stats = run_filter(tmp_path)

    out = paths.pipeline_paths(tmp_path)
    lines = len(out.filtered.read_text(encoding="utf-8").splitlines())
    refined = read_refined(tmp_path)
    kept = sum(1 for v in read_verdicts(tmp_path) if v["verdict"] == "kept")
    assert lines == stats["scanned"]
    assert len(refined) == kept == stats["kept"]
    assert stats["kept"] == stats["scanned"] - stats["dropped_total"]


def test_refined_json_is_an_array_of_kept_records_in_order(
    tmp_path, ingest_settings
):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0, title="Satu"),
            normalized_record(identifier="oai:2", receipt_index=1, abstract_state="absent"),
            normalized_record(identifier="oai:3", receipt_index=2, title="Tiga"),
        ],
    )

    run_filter(tmp_path)

    refined = read_refined(tmp_path)
    assert isinstance(refined, list)
    assert [element["title"] for element in refined] == ["Satu", "Tiga"]
    # Originals stay original; the converged copies are the embedder's input.
    assert refined[0]["title"] == "Satu"
    assert refined[0]["title_normalized"] == "Satu"
    # `date` falls back to UNKNOWN_DATE when the source had none.
    assert refined[0]["date"] == "Tanggal tidak diketahui"


def test_refined_element_carries_dublin_core_from_harvested_through_filter(
    tmp_path, ingest_settings
):
    # End to end: the harvested `dc` keys and header sets must reach the
    # `refined.json` element, not come back as `[]`. This is the defect.
    ingest_settings(temp_dir=str(tmp_path))
    write_harvested(
        tmp_path,
        [
            harvested_line(
                identifier="oai:1",
                description="Abstrak yang cukup panjang untuk dipertahankan.",
                dc_type=["Article"],
                dc_subject=["Teknik", "Air"],
                dc_language=["id"],
                dc_publisher=["Undip"],
                sets=["undip:article"],
            )
        ],
    )
    run_normalize(tmp_path)
    run_filter(tmp_path)

    element = read_refined(tmp_path)[0]
    assert element["dc_type"] == ["Article"]
    assert element["dc_subject"] == ["Teknik", "Air"]
    assert element["dc_language"] == ["id"]
    assert element["dc_publisher"] == ["Undip"]
    assert element["sets"] == ["undip:article"]


def test_refined_element_dublin_core_is_empty_lists_never_null(
    tmp_path, ingest_settings
):
    # A record with none of the five must still carry the keys as `[]`, never
    # `None` and never missing.
    ingest_settings(temp_dir=str(tmp_path))
    write_harvested(
        tmp_path,
        [
            harvested_line(
                identifier="oai:1",
                description="Abstrak yang cukup panjang untuk dipertahankan.",
            )
        ],
    )
    run_normalize(tmp_path)
    run_filter(tmp_path)

    element = read_refined(tmp_path)[0]
    for key in ("dc_type", "dc_subject", "dc_language", "dc_publisher", "sets"):
        assert key in element
        assert element[key] == []


def test_stage_3_is_byte_identical_on_rerun(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1, abstract_state="absent"),
        ],
    )

    run_filter(tmp_path)
    out = paths.pipeline_paths(tmp_path)
    first_filtered = out.filtered.read_bytes()
    first_refined = out.refined.read_bytes()

    run_filter(tmp_path)

    assert out.filtered.read_bytes() == first_filtered
    assert out.refined.read_bytes() == first_refined


def test_crash_between_renames_leaves_parseable_refined_and_rerun_repairs(
    tmp_path, ingest_settings, monkeypatch
):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1),
        ],
    )
    out = paths.pipeline_paths(tmp_path)

    real_replace = filter_stage.os.replace
    calls = {"n": 0}

    def crash_on_filtered(src, dst):
        calls["n"] += 1
        # First rename is `refined.json`; crash on the second.
        if calls["n"] == 2:
            raise RuntimeError("simulated crash between renames")
        return real_replace(src, dst)

    monkeypatch.setattr(filter_stage.os, "replace", crash_on_filtered)
    with pytest.raises(RuntimeError):
        run_filter(tmp_path)
    monkeypatch.setattr(filter_stage.os, "replace", real_replace)

    # `refined.json` landed and parses; `filtered.jsonl` is absent (stale).
    assert len(read_refined(tmp_path)) == 2
    assert not out.filtered.exists()

    run_filter(tmp_path)
    assert len(read_refined(tmp_path)) == 2
    assert len(read_verdicts(tmp_path)) == 2


def test_stage_3_refuses_a_stale_manifest(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    out = write_normalized(tmp_path, [normalized_record()])
    # The harvest changed after normalize: its hash no longer matches.
    out.harvested.write_text('{"receipt_index": 99}\n', encoding="utf-8")

    with pytest.raises(ValueError) as error:
        run_filter(tmp_path)
    assert "input_sha256" in str(error.value)


def test_stage_3_refuses_a_normalized_file_that_disagrees_with_the_manifest(
    tmp_path, ingest_settings
):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1),
        ],
    )
    out = paths.pipeline_paths(tmp_path)
    # The manifest keeps promising five records; the file holds two.
    manifest = json.loads(out.normalize_manifest.read_text(encoding="utf-8"))
    manifest["record_count"] = 5
    out.normalize_manifest.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError) as error:
        run_filter(tmp_path)
    message = str(error.value)
    assert "5" in message and "2" in message
    assert "truncated" in message
    assert not out.filtered.exists()


def test_filter_accepts_a_matching_count(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1),
        ],
    )

    # Same fixture and honest manifest: the new count check must not reject the
    # normal path.
    run_filter(tmp_path)
    assert len(read_verdicts(tmp_path)) == 2


def test_stage_3_refuses_a_missing_manifest(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    out = write_normalized(tmp_path, [normalized_record()])
    out.normalize_manifest.unlink()

    with pytest.raises(ValueError) as error:
        run_filter(tmp_path)
    assert "normalize_manifest.json" in str(error.value)


def test_stage_3_refuses_a_manifest_from_another_filter_version(
    tmp_path, ingest_settings
):
    ingest_settings(temp_dir=str(tmp_path))
    out = write_normalized(tmp_path, [normalized_record()])
    manifest = json.loads(out.normalize_manifest.read_text(encoding="utf-8"))
    manifest["filter_version"] = "stale0000000000"
    out.normalize_manifest.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError) as error:
        run_filter(tmp_path)
    assert "filter_version" in str(error.value)
