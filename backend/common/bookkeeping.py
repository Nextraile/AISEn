"""Filenames of the files a run leaves behind under `TEMP_DIR`.

These three are run bookkeeping, not pipeline output: the append-only run
history, the in-progress marker, and the blocked-OAI-sync marker. Both the
ingestion CLI and the serving app read or write them, and the serving image
ships no `ingestion/` package, so the names live here, in `common/`, which both
images copy. Neither importer spells a filename itself; change a name here and
both sides follow.

The module has no side effects at import: each path is resolved from `TEMP_DIR`
at call time, so a scratch `TEMP_DIR` never appends to the live history or
consumes the live marker.
"""

from __future__ import annotations

from pathlib import Path

from .config import SETTINGS

HISTORY_FILENAME = "history.json"
RUN_MARKER_FILENAME = "ingest_in_progress.json"
SYNC_FAILURE_FILENAME = "oai_sync_failure.json"


def _under_temp_dir(filename: str, temp_dir: str | Path | None) -> Path:
    """`filename` inside `temp_dir`, or inside the configured `TEMP_DIR`."""
    return Path(temp_dir or SETTINGS.temp_dir) / filename


def history_path(temp_dir: str | Path | None = None) -> Path:
    """The append-only JSONL that records every successful run."""
    return _under_temp_dir(HISTORY_FILENAME, temp_dir)


def run_marker_path(temp_dir: str | Path | None = None) -> Path:
    """The marker a live run holds so a later process can detect a hard kill."""
    return _under_temp_dir(RUN_MARKER_FILENAME, temp_dir)


def sync_failure_path(temp_dir: str | Path | None = None) -> Path:
    """Where the most recent blocked OAI sync is exposed to the API watcher."""
    return _under_temp_dir(SYNC_FAILURE_FILENAME, temp_dir)
