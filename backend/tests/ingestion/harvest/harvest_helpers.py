"""Helpers shared by the `ingestion/harvest/` and journal tests."""

import json

from ingestion.harvest import stage
from ingestion.support import paths
from tests.support.fakes import FakeRecord, make_metadata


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
