"""The resumable harvest state: resume snapshot, payload, dropped counters."""

from __future__ import annotations

from ..journal import _load_harvest_state
from ..reporting import ProgressReporter, _utc_now
from ..support.paths import harvest_paths, pipeline_paths
from .records import STATE_SCHEMA


def _resume_snapshot() -> dict | None:
    """What a run is about to inherit, or None if it starts from scratch.

    Read before the harvest stage runs, so the history entry says "resumed at
    200" instead of leaving the reader to infer it from a target of 500. Only
    the readable numbers are recorded: the cursor itself is an opaque, URL-
    encoded resume detail and would be noise in a history file.
    """
    paths = harvest_paths()
    try:
        handle = pipeline_paths().harvested.open("r", encoding="utf-8")
    except OSError:
        return None
    records = 0
    bytes_read = 0
    progress = ProgressReporter(
        "harvest_resume", total=None,
        message="harvest resume snapshot progress",
    )
    def resume_snapshot() -> tuple[int, dict[str, object]]:
        return records, {"bytes_read": bytes_read, "records_read": records}

    with handle:
        for line in progress.iterate(handle, resume_snapshot):
            bytes_read += len(line.encode("utf-8"))
            if line.strip():
                records += 1
                progress.report(
                    records, extra={"bytes_read": bytes_read, "records_read": records}
                )
    if not records:
        return None
    state = _load_harvest_state(paths["state"]) or {}
    return {"records": records, "scanned": state.get("scanned")}


def _state_payload(
    existing: dict | None,
    *,
    next_token: str | None,
    written: int,
    scanned: int,
    dropped: dict[str, int],
    target: int,
    endpoint: str,
) -> dict:
    """Merge the resume fields into whatever the state already holds.

    `from` and `from_granularity` belong to the sync stage; a harvest run must
    not clear them, or the next `--sync` would lose its window.
    """
    payload = dict(existing or {})
    payload.update({
        "schema": STATE_SCHEMA,
        "next_token": next_token,
        "written": written,
        "scanned": scanned,
        "dropped": dict(dropped),
        "target": target,
        "endpoint": endpoint,
        "updated_at": _utc_now(),
    })
    return payload


def _merge_dropped(*counts: dict[str, int]) -> dict[str, int]:
    merged: dict[str, int] = {}
    for count in counts:
        for reason, value in count.items():
            merged[reason] = merged.get(reason, 0) + int(value)
    return merged
