"""Sandbox `temp_dir` for the tests in this package."""

import dataclasses

import pytest

from ingestion.support import settings as ingestion_settings


@pytest.fixture(autouse=True)
def index_temp_dir(monkeypatch, tmp_path):
    """Point the active settings' `temp_dir` at a per-test directory.

    Tests here that omit `temp_dir=` fall back to `settings.get().temp_dir`
    (`ingestion/support/paths.py`), which is the real `backend/data/temp`.
    Patching `_current` leaves a later `ingest_settings(...)` call replacing
    this object, so it keeps the sandbox unless it overrides `temp_dir`.
    """
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir(parents=True, exist_ok=True)
    current = dataclasses.replace(ingestion_settings.get(), temp_dir=str(temp_dir))
    monkeypatch.setattr(ingestion_settings, "_current", current)
    return temp_dir
