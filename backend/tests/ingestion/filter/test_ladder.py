"""Filter ladder: exactly one reason per record, first match wins."""

import ast
from pathlib import Path

import pytest

from ingestion.filter import ladder
from tests.support.filter_fixtures import (
    normalized_record,
    read_verdicts,
    run_filter,
    write_normalized,
)


@pytest.mark.parametrize(
    "record, expected",
    [
        (
            [normalized_record(identifier="oai:1", receipt_index=0),
             normalized_record(identifier="oai:1", receipt_index=1)],
            ["superseded", None],
        ),
        ([normalized_record(deleted=True)], ["deleted"]),
        ([normalized_record(identifier="", url="")], ["missing_identity"]),
        (
            [normalized_record(title="Lembar penilaian sejawat")],
            ["administrative"],
        ),
        ([normalized_record(abstract_state="absent")], ["no_abstract"]),
        ([normalized_record(abstract_state="placeholder")], ["placeholder_abstract"]),
    ],
)
def test_exactly_one_reason_per_record(
    tmp_path, ingest_settings, record, expected
):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(tmp_path, record)

    run_filter(tmp_path)

    verdicts = read_verdicts(tmp_path)
    assert [verdict["reason"] for verdict in verdicts] == expected
    for verdict in verdicts:
        assert (verdict["verdict"] == "kept") == (verdict["reason"] is None)


def test_no_duplicate_reason_and_no_duplicate_of_field(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", title="Sama"),
            normalized_record(identifier="oai:2", title="Sama"),
        ],
    )

    run_filter(tmp_path)

    verdicts = read_verdicts(tmp_path)
    assert {verdict["reason"] for verdict in verdicts} == {None}
    for verdict in verdicts:
        assert "duplicate_of" not in verdict
        assert set(verdict) == {
            "oai_identifier", "receipt_index", "verdict", "reason",
            "filter_version",
        }


def test_latest_is_computed_over_tombstones_too(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    # The tombstone is the newest version; the live record is stale.
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0, deleted=False),
            normalized_record(identifier="oai:1", receipt_index=5, deleted=True),
        ],
    )

    stats = run_filter(tmp_path)

    # The tombstone is the newest version: it survives rule 1 and rule 2 rejects
    # it. The earlier live record is superseded by it, never reaching the rest.
    assert stats["dropped"] == {"superseded": 1, "deleted": 1}


def test_identity_less_record_is_missing_identity_not_superseded(
    tmp_path, ingest_settings
):
    ingest_settings(temp_dir=str(tmp_path))
    # Both identifier and url empty: Pass 0 skips it, so rule 1 must not look it
    # up (that would raise KeyError) and rule 3 rejects it.
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="", url="", receipt_index=0),
            normalized_record(identifier="", url="", receipt_index=1),
        ],
    )

    stats = run_filter(tmp_path)

    assert stats["dropped"] == {"missing_identity": 2}


def test_pipeline_defines_each_ladder_constant_once():
    source_path = Path(ladder.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    assigned = [
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    ]
    for name in (
        "FILTER_LADDER_VERSION",
        "ADMINISTRATIVE_TITLE_MARKER",
        "ADMINISTRATIVE_URL_MARKER",
    ):
        assert assigned.count(name) == 1, name
