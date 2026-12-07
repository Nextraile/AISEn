"""Durable writes and the stage-1 artifact reader.

`_atomic_write` lives here rather than beside one of its consumers because the
harvest stage and the incremental sync stage both need it, and naming the module
after either would force the other to import across a responsibility boundary.
`_read_harvested` sits here for the same reason: both stage 1 and its sync read
`harvested.jsonl`.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

from .reporting import ProgressReporter

log = logging.getLogger("aisen.ingest")


def _fsync_directory(directory: Path) -> None:
    """Make a rename durable. Best effort: POSIX only, silent where unsupported."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write(path: Path, text: str) -> None:
    """Replace `path` in one step, so a crash never leaves it half-written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    _fsync_directory(path.parent)


def _write(path: Path, text: str) -> None:
    """Call the ingest module's `_atomic_write` so tests can substitute it.

    Deliberate. `tests/test_ingest.py` assigns `ingest._atomic_write` directly and
    asserts on what it observes; resolving the module-local name here would
    leave those spies dead and the tests would pass while observing nothing.
    Do not "clean this up" into a direct call. Every ingestion module that
    persists durable state -- `harvest.py`, `sync.py`, `sync_state.py`,
    `index.py` and this one -- routes the write through it for that reason.

    The lookup covers both ways the module can be registered. The suite does
    `from ingestion import ingest`, which registers `ingestion.ingest`; the
    production entry point is `python -m ingestion.ingest`, which registers the
    module as `__main__` and never under its package name. Keying only on
    `__package__ + ".ingest"` therefore raised `KeyError` on every durable write
    the CLI attempted.

    When both lookups miss -- the module registered under some other name -- this
    raises rather than returning `None`. Returning `None` turned the failure into
    an `AttributeError: 'NoneType' object has no attribute '_atomic_write'` from
    inside the write path, after the harvest had already done its work; the error
    here names the entry point.
    """
    module = sys.modules.get(__package__ + ".ingest") or sys.modules.get("__main__")
    if module is None:
        raise RuntimeError(
            "ingestion.journal cannot resolve the `ingest` module; run the CLI "
            "as `python -m ingestion.ingest` or import `ingestion.ingest` first"
        )
    return module._atomic_write(path, text)


def _load_harvest_state(path: Path) -> dict | None:
    """Read the cursor written by the previous page, or None on a fresh start."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _read_harvested(
    path: Path,
    *,
    stats: dict | None = None,
) -> tuple[list[dict], dict]:
    """Load `harvested.jsonl`, accounting for every line it discards.

    Records are returned in file order and duplicate identifiers are **kept**:
    a later `--sync` appends a new version of an identifier under the same
    identifier, and version resolution is stage 3's job, decided by
    `receipt_index` (plan §5a).

    The summary carries the numbers a resumed stage-1 run needs so that
    `scanned == written + dropped_total` still holds: `scanned`, `kept`,
    `dropped`, `dropped_total`, `max_receipt_index` and `bytes_read`.
    """
    items: list[dict] = []
    dropped: dict[str, int] = {}
    max_receipt_index = -1
    bytes_read = 0
    records_scanned = 0

    def read_snapshot() -> tuple[int, dict[str, object]]:
        return records_scanned, {
            "kept": len(items),
            "dropped": dropped.copy(),
            "dropped_total": sum(dropped.values()),
            "bytes_read": bytes_read,
        }

    try:
        handle = path.open("r", encoding="utf-8")
    except OSError:
        summary = {
            "scanned": 0, "kept": 0, "dropped": {},
            "dropped_total": 0, "max_receipt_index": -1, "bytes_read": 0,
        }
        if stats is not None:
            stats.update(summary)
        return items, summary

    # The number of entries is not known without a second full file pass.
    # Keep the shared progress unit as records and expose bytes as a secondary
    # counter rather than making this stage's done/rate units differ.
    progress = ProgressReporter(
        "harvested_read", total=None, message="harvested read progress"
    )

    with handle:
        for line in progress.iterate(handle, read_snapshot):
            bytes_read += len(line.encode("utf-8"))
            stripped = line.strip()
            if not stripped:
                continue

            records_scanned += 1
            try:
                entry = json.loads(stripped)
            except ValueError:
                # Stage 1 writes through `_atomic_write`, so this is corruption
                # rather than a torn append; either way it is counted, not lost.
                dropped["malformed_json"] = dropped.get("malformed_json", 0) + 1
            else:
                if not isinstance(entry, dict):
                    dropped["invalid_entry"] = dropped.get("invalid_entry", 0) + 1
                else:
                    items.append(entry)
                    receipt_index = entry.get("receipt_index")
                    if isinstance(receipt_index, int) and receipt_index > max_receipt_index:
                        max_receipt_index = receipt_index

            progress.report(
                records_scanned,
                extra={
                    "kept": len(items),
                    "dropped": dropped.copy(),
                    "dropped_total": sum(dropped.values()),
                    "bytes_read": bytes_read,
                },
            )

    summary = {
        "scanned": records_scanned,
        "kept": len(items),
        "dropped": dropped.copy(),
        "dropped_total": sum(dropped.values()),
        "max_receipt_index": max_receipt_index,
        "bytes_read": bytes_read,
    }
    if stats is not None:
        stats.update(summary)
    log.info(
        "harvested read complete",
        extra={"event": "harvested_read_completed", "extra_data": {"stage": "harvested_read", **summary}},
    )
    return items, summary
