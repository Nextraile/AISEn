"""Durable state for the incremental OAI-PMH 2.0 sync.

The checkpoint, the pending journal, and the blocked-record marker all live
here because `--sync` refuses to advance one without the others; keeping them
in a module of their own makes that coupling visible instead of scattered
through `ingestion/cli/main.py`.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

from ..support import durable, settings
from ..harvest.client import OAIRecordError
from ..support.paths import sync_failure_path, sync_pending_path, sync_state_path
from ..reporting import _utc_now
from .datestamps import (
    _format_oai_datestamp, _granularity_unit, _latest_datestamp,
    _parse_oai_datestamp,
)

log = logging.getLogger("aisen.ingest")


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
    durable._atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _clear_sync_failure() -> None:
    """Clear the previous alert only after a complete sync commits successfully."""
    sync_failure_path().unlink(missing_ok=True)


def reset_incremental_sync_state(
    temp_dir: str | Path | None = None,
) -> None:
    """Discard sync watermarks after a successful full harvest and index rebuild."""
    sync_pending_path(temp_dir).unlink(missing_ok=True)
    sync_state_path(temp_dir).unlink(missing_ok=True)


def _hidden_edits(old_items: list[dict], new_items: list[dict]) -> int:
    """Count records whose `dc_sha256` changed while `oai_datestamp` did not.

    This is the datestamp-blind edit detector: eprints2 can rewrite an
    abstract without touching the header. Comparison is against the newest old
    version of each identifier, because that is the copy the snapshot replaces.
    """
    latest_old: dict[str, dict] = {}
    for item in old_items:
        identifier = str(item.get("oai_identifier") or "")
        if not identifier:
            continue
        current = latest_old.get(identifier)
        if current is None:
            latest_old[identifier] = item
            continue
        if int(item.get("receipt_index") or -1) >= int(
            current.get("receipt_index") or -1
        ):
            latest_old[identifier] = item

    changed = 0
    for item in new_items:
        old = latest_old.get(str(item.get("oai_identifier") or ""))
        if old is None:
            continue
        if str(old.get("oai_datestamp") or "") != str(item.get("oai_datestamp") or ""):
            continue
        if old.get("dc_sha256") != item.get("dc_sha256"):
            changed += 1
    return changed


def _resolve_from(
    previous_state: dict | None,
    existing_items: list[dict],
    granularity: str,
    earliest_at: datetime,
    endpoint: str,
) -> datetime:
    """Where the delta window starts.

    A completed sync stores the `from` value to reuse, already reduced by one
    granularity unit. Without one, the artifact's newest datestamp anchors the
    first sync; a corpus with no usable datestamps falls back to the
    repository's earliest datestamp (a full re-list, but safe).
    """
    saved_from = ""
    if previous_state:
        if previous_state.get("endpoint") not in (None, endpoint):
            raise ValueError(
                "The saved OAI sync watermark belongs to a different endpoint. "
                "Review TEMP_DIR/harvest_state.json before changing OAI_ENDPOINT."
            )
        saved_from = str(previous_state.get("from") or "").strip()
        if saved_from:
            try:
                return _parse_oai_datestamp(saved_from, granularity)
            except ValueError:
                log.warning(
                    "saved OAI sync watermark is unreadable; re-anchoring the window",
                    extra={"event": "oai_sync_granularity_changed"},
                )

    latest = _latest_datestamp(existing_items, granularity)
    if latest is not None:
        from_at = latest - _granularity_unit(granularity)
        log.info(
            "first OAI sync anchored to harvested datestamps",
            extra={"event": "oai_sync_baseline_anchored", "extra_data": {
                "latest_baseline_datestamp": _format_oai_datestamp(
                    latest, granularity
                ),
                "from": _format_oai_datestamp(from_at, granularity),
            }},
        )
        return from_at

    log.warning(
        "harvested artifact has no usable OAI datestamps; the first OAI sync "
        "starts at earliestDatestamp",
        extra={"event": "oai_sync_baseline_datestamps_unavailable"},
    )
    return earliest_at
