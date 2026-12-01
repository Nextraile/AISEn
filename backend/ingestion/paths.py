"""Where each stage keeps its journal, cursor, and resume markers."""

from __future__ import annotations

from pathlib import Path

from . import settings


# ---- harvest state ---------------------------------------------------------
# Everything a resumed harvest needs lives in data/temp/. The final output stays
# data/documents.json so the index build and the docs keep pointing at one file.
def harvest_paths(temp_dir: str | Path | None = None) -> dict[str, Path]:
    """Locations of the harvest journal, its cursor, and the final output."""
    s = settings.get()
    base = Path(temp_dir or s.temp_dir)
    return {
        "journal": base / "harvest.jsonl",
        "state": base / "harvest_state.json",
        "output": Path(s.ingest_json_path),
    }


# ---- incremental OAI-PMH sync ----------------------------------------------
def sync_state_path(temp_dir: str | Path | None = None) -> Path:
    """Where the last fully applied incremental OAI sync is recorded."""
    return Path(temp_dir or settings.get().temp_dir) / "oai_sync_state.json"


def sync_pending_path(temp_dir: str | Path | None = None) -> Path:
    """Durable changes waiting for their Chroma updates and checkpoint commit."""
    return Path(temp_dir or settings.get().temp_dir) / "oai_sync_pending.json"


def sync_failure_path() -> Path:
    """Where the most recent blocked OAI sync is exposed to the API watcher."""
    return Path(settings.get().ingest_json_path).parent / "oai_sync_failure.json"


# ---- index -----------------------------------------------------------------
def index_state_path(temp_dir: str | Path | None = None) -> Path:
    """Where an interrupted index build leaves its phase marker and count."""
    return Path(temp_dir or settings.get().temp_dir) / "index_state.json"
