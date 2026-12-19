"""Filter output verification: the two outputs must agree with each other."""

import json

import pytest

from ingestion.filter import verify
from ingestion.support import paths
from tests.support.filter_fixtures import (
    normalized_record,
    read_verdicts,
    run_filter,
    write_normalized,
)


def test_stage_3_refuses_outputs_that_disagree_on_line_count(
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
    run_filter(tmp_path)
    out = paths.pipeline_paths(tmp_path)
    # Drop one verdict line: the pair now disagrees.
    lines = out.filtered.read_text(encoding="utf-8").splitlines()
    out.filtered.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")

    with pytest.raises(ValueError) as error:
        verify.verify_outputs(temp_dir=str(tmp_path))
    assert "disagree" in str(error.value)


def test_stage_3_refuses_outputs_that_disagree_on_filter_version(
    tmp_path, ingest_settings
):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(tmp_path, [normalized_record()])
    run_filter(tmp_path)
    out = paths.pipeline_paths(tmp_path)
    refined = json.loads(out.refined.read_text(encoding="utf-8"))
    refined[0]["filter_version"] = "stale0000000000"
    out.refined.write_text(json.dumps(refined), encoding="utf-8")

    with pytest.raises(ValueError) as error:
        verify.verify_outputs(temp_dir=str(tmp_path))
    assert "filter_version" in str(error.value)


def test_verify_outputs_detects_stale_pair_with_matching_counts(
    tmp_path, ingest_settings
):
    # The crash-between-renames case: stale `filtered.jsonl`, fresh
    # `refined.json`, same line count and same kept count over a different set.
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1),
        ],
    )
    run_filter(tmp_path)
    out = paths.pipeline_paths(tmp_path)
    # Swap the identity on one kept verdict line: counts stay identical, the
    # records do not.
    verdicts = read_verdicts(tmp_path)
    for verdict in verdicts:
        if verdict["verdict"] == "kept" and verdict["oai_identifier"] == "oai:1":
            verdict["oai_identifier"] = "oai:stale"
    out.filtered.write_text(
        "".join(json.dumps(v) + "\n" for v in verdicts), encoding="utf-8"
    )

    with pytest.raises(ValueError) as error:
        verify.verify_outputs(temp_dir=str(tmp_path))
    assert "disagree" in str(error.value)
    assert "oai:stale" in str(error.value)


def test_verify_outputs_accepts_an_honest_pair(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1),
        ],
    )
    run_filter(tmp_path)

    # An honest pair passes; the identity check must not over-reject.
    verify.verify_outputs(temp_dir=str(tmp_path))


def test_verify_outputs_detects_reordered_kept_sequence(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1),
        ],
    )
    run_filter(tmp_path)
    out = paths.pipeline_paths(tmp_path)
    # Same kept records, reversed order: identities differ in sequence.
    verdicts = read_verdicts(tmp_path)
    kept = [v for v in verdicts if v["verdict"] == "kept"]
    rejected = [v for v in verdicts if v["verdict"] != "kept"]
    out.filtered.write_text(
        "".join(json.dumps(v) + "\n" for v in list(reversed(kept)) + rejected),
        encoding="utf-8",
    )

    with pytest.raises(ValueError) as error:
        verify.verify_outputs(temp_dir=str(tmp_path))
    assert "disagree" in str(error.value)


def test_verify_outputs_validates_the_given_out_paths(tmp_path, ingest_settings):
    # Non-default filenames: the default names under the same directory must be
    # ignored, and the paths passed in are the ones read.
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [normalized_record(identifier="oai:1", receipt_index=0)],
    )
    run_filter(tmp_path)
    default = paths.pipeline_paths(tmp_path)
    custom = paths.PipelinePaths(
        harvested=default.harvested,
        normalized=default.normalized,
        normalize_manifest=default.normalize_manifest,
        filtered=tmp_path / "custom_filtered.jsonl",
        refined=tmp_path / "custom_refined.json",
    )
    custom.filtered.write_text(default.filtered.read_text(encoding="utf-8"), encoding="utf-8")
    custom.refined.write_text(default.refined.read_text(encoding="utf-8"), encoding="utf-8")
    # Break the default pair: only the given paths are honest.
    default.refined.write_text("[]", encoding="utf-8")

    # Honest given pair passes even though the default names are broken.
    verify.verify_outputs(out_paths=custom)

    # Break the given pair instead: it must be the one reported.
    custom.refined.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError) as error:
        verify.verify_outputs(out_paths=custom)
    assert "custom_filtered.jsonl" in str(error.value)
