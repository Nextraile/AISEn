"""The five pipeline artifacts are named in exactly one place."""

import dataclasses

import pytest

from ingestion.support import paths


# ---------- default root ----------
def test_default_root_is_the_configured_temp_dir(ingest_settings, tmp_path):
    temp_dir = tmp_path / "temp"
    ingest_settings(temp_dir=str(temp_dir))

    artifact = paths.pipeline_paths()

    assert artifact.harvested == temp_dir / "harvested.jsonl"
    assert artifact.normalized == temp_dir / "normalized.jsonl"
    assert artifact.normalize_manifest == temp_dir / "normalize_manifest.json"
    assert artifact.filtered == temp_dir / "filtered.jsonl"
    assert artifact.refined == temp_dir / "refined.json"


# ---------- injected root ----------
def test_injected_root_is_honoured_for_all_five(tmp_path):
    root = tmp_path / "sandbox"

    artifact = paths.pipeline_paths(root)

    assert artifact.harvested == root / "harvested.jsonl"
    assert artifact.normalized == root / "normalized.jsonl"
    assert artifact.normalize_manifest == root / "normalize_manifest.json"
    assert artifact.filtered == root / "filtered.jsonl"
    assert artifact.refined == root / "refined.json"


def test_pipeline_paths_is_frozen(tmp_path):
    artifact = paths.pipeline_paths(tmp_path)

    with pytest.raises(dataclasses.FrozenInstanceError):
        artifact.harvested = tmp_path / "other.jsonl"


def test_the_five_paths_are_distinct(tmp_path):
    artifact = paths.pipeline_paths(tmp_path)

    names = [field.name for field in dataclasses.fields(artifact)]
    assert names == [
        "harvested", "normalized", "normalize_manifest", "filtered", "refined",
    ]
    values = [getattr(artifact, name) for name in names]
    assert len(set(values)) == len(values)
