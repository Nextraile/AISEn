"""Durable state for the incremental OAI-PMH sync.

The checkpoint, the pending journal, and the blocked-record marker all live
here because `--sync` refuses to advance one without the others; keeping them
in a module of their own makes that coupling visible instead of scattered
through `ingest.py`.
"""

from __future__ import annotations

import json
from pathlib import Path

from . import settings
from .harvest import OAIRecordError
from .journal import _write
from .paths import sync_failure_path, sync_pending_path, sync_state_path
from .reporting import _utc_now


def _validate_sync_paths(json_path: str | Path, db_path: str | Path) -> None:
    """Keep one shared sync checkpoint bound to its configured corpus and DB.

    The checkpoint and pending journal live under TEMP_DIR, so allowing
    per-run JSON/Chroma overrides would let one corpus advance another corpus's
    watermark. Refuse those overrides until sync state is scoped per target.
    """
    s = settings.get()
    configured_json = Path(s.ingest_json_path).expanduser().resolve()
    requested_json = Path(json_path).expanduser().resolve()
    configured_db = Path(s.db_path).expanduser().resolve()
    requested_db = Path(db_path).expanduser().resolve()

    if requested_json != configured_json or requested_db != configured_db:
        raise ValueError(
            "--sync must use the configured INGEST_JSON_PATH and CHROMA_DB_PATH "
            "because its checkpoint and pending journal are shared under TEMP_DIR. "
            "Remove --json/--db overrides or change the environment settings "
            "before running --sync."
        )


def _write_sync_failure(error: OAIRecordError) -> None:
    """Persist a blocked-record marker without pretending the corpus advanced."""
    payload = {
        "status": "blocked",
        "kind": "oai_record",
        "error_type": type(error).__name__,
        "error": str(error),
        "occurred_at": _utc_now(),
    }
    path = sync_failure_path()
    _write(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _clear_sync_failure() -> None:
    """Clear the previous alert only after a complete sync commits successfully."""
    sync_failure_path().unlink(missing_ok=True)


def save_incremental_sync_state(
    state: dict,
    temp_dir: str | Path | None = None,
) -> None:
    """Commit the OAI checkpoint after the JSON and Chroma stores both succeed."""
    path = sync_state_path(temp_dir)
    _write(path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    sync_pending_path(temp_dir).unlink(missing_ok=True)


def reset_incremental_sync_state(
    temp_dir: str | Path | None = None,
) -> None:
    """Discard sync watermarks after a successful full harvest and index rebuild."""
    sync_pending_path(temp_dir).unlink(missing_ok=True)
    sync_state_path(temp_dir).unlink(missing_ok=True)
