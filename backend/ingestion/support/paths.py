"""Where each stage keeps its journal, cursor, resume markers, and artifact."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from common import bookkeeping

from . import settings


# ---- harvest state ---------------------------------------------------------
# Everything a resumed harvest needs lives in data/temp/. Stage 1 writes the raw
# `harvested.jsonl`; the index reads the filter's `refined.json` (commit 6).
def harvest_paths(temp_dir: str | Path | None = None) -> dict[str, Path]:
    """Locations of the stage-1 artifact and its cursor."""
    s = settings.get()
    base = Path(temp_dir or s.temp_dir)
    return {
        # The stage-1 artifact. One name for one artifact: stage 1 writes
        # `harvested.jsonl` (see `pipeline_paths().harvested`), so `journal`
        # names that same file rather than a second, older `harvest.jsonl`.
        "journal": base / "harvested.jsonl",
        "state": base / "harvest_state.json",
    }


# ---- incremental OAI-PMH 2.0 sync ----------------------------------------------
def sync_state_path(temp_dir: str | Path | None = None) -> Path:
    """Where the last fully applied incremental OAI sync is recorded."""
    return Path(temp_dir or settings.get().temp_dir) / "oai_sync_state.json"


def sync_pending_path(temp_dir: str | Path | None = None) -> Path:
    """Durable changes waiting for their Chroma updates and checkpoint commit."""
    return Path(temp_dir or settings.get().temp_dir) / "oai_sync_pending.json"


def sync_failure_path(temp_dir: str | Path | None = None) -> Path:
    """Where the most recent blocked OAI sync is exposed to the API watcher."""
    # Shared with `service/main.py`; see `common/bookkeeping.py` for the owner.
    return bookkeeping.sync_failure_path(temp_dir or settings.get().temp_dir)


# ---- run bookkeeping -------------------------------------------------------
# The run history, the in-progress marker, and the blocked-sync marker are run
# bookkeeping, not pipeline output, so they follow `TEMP_DIR` like every other
# file a run writes: a scratch `TEMP_DIR` must not append to the live history
# or consume the live marker. `common/bookkeeping.py` owns the three filenames
# so `service/main.py` (which has no `ingestion/` package) imports the same one.
def history_path(temp_dir: str | Path | None = None) -> Path:
    """The append-only JSONL that records every successful run."""
    return bookkeeping.history_path(temp_dir or settings.get().temp_dir)


def run_marker_path(temp_dir: str | Path | None = None) -> Path:
    """The marker a live run holds so a later process can detect a hard kill."""
    return bookkeeping.run_marker_path(temp_dir or settings.get().temp_dir)


# ---- index -----------------------------------------------------------------
def index_state_path(temp_dir: str | Path | None = None) -> Path:
    """Where an interrupted index build leaves its phase marker and count."""
    return Path(temp_dir or settings.get().temp_dir) / "index_state.json"


# ---- pipeline artifacts (four-stage pipeline) -------------------------------
@dataclass(frozen=True)
class PipelinePaths:
    """The durable artifact of each stage in the four-stage pipeline."""

    harvested: Path
    normalized: Path
    normalize_manifest: Path
    filtered: Path
    refined: Path


def pipeline_paths(temp_dir: str | Path | None = None) -> PipelinePaths:
    """Locations of the five artifacts the four-stage pipeline reads and writes.

    All five live under `TEMP_DIR`: `refined.json` is the last intermediate, not
    the final output.
    """
    base = Path(temp_dir or settings.get().temp_dir)
    return PipelinePaths(
        harvested=base / "harvested.jsonl",
        normalized=base / "normalized.jsonl",
        normalize_manifest=base / "normalize_manifest.json",
        filtered=base / "filtered.jsonl",
        refined=base / "refined.json",
    )
