"""Durable writes and the harvest journal.

`_atomic_write` lives here rather than beside one of its consumers because the
harvest stage and the incremental sync stage both need it, and naming the module
after either would force the other to import across a responsibility boundary.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Sequence

from .paths import harvest_paths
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


def _read_journal(
    path: Path,
    *,
    stats: dict | None = None,
) -> tuple[list[dict], set[str]]:
    """Load valid journal records and account for every discarded entry.

    A page is appended before the cursor advances, so replay can leave duplicate
    identifiers in the journal. A hard kill can also leave a torn final line.
    Both are recoverable, but neither is silently discarded: the completion
    event reports each reason and reconciles scanned = kept + dropped_total.
    """
    items: list[dict] = []
    seen: set[str] = set()
    try:
        handle = path.open("r", encoding="utf-8")
    except OSError:
        if stats is not None:
            stats.update({
                "scanned": 0, "kept": 0, "dropped": {},
                "dropped_total": 0, "bytes_read": 0,
            })
        return items, seen

    # The number of entries is not known without a second full file pass.
    # Keep the shared progress unit as records and expose bytes as a secondary
    # counter rather than making this stage's done/rate units differ.
    progress = ProgressReporter(
        "journal_read", total=None, message="journal read progress"
    )
    bytes_read = 0
    records_scanned = 0
    dropped: dict[str, int] = {}
    def read_snapshot() -> tuple[int, dict[str, object]]:
        return records_scanned, {
            "kept": len(items),
            "dropped": dropped.copy(),
            "dropped_total": sum(dropped.values()),
            "bytes_read": bytes_read,
        }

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
                # A torn final line from a hard kill: the cursor is authoritative.
                dropped["malformed_json"] = dropped.get("malformed_json", 0) + 1
            else:
                if not isinstance(entry, dict):
                    dropped["invalid_entry"] = dropped.get("invalid_entry", 0) + 1
                else:
                    raw_identifier = entry.pop("_identifier", None)
                    identifier = str(
                        raw_identifier
                        or entry.get("oai_identifier")
                        or (f"url:{entry.get('url')}" if entry.get("url") else "")
                    ).strip()
                    if not identifier:
                        dropped["missing_identity"] = dropped.get("missing_identity", 0) + 1
                    elif identifier in seen:
                        dropped["duplicate"] = dropped.get("duplicate", 0) + 1
                    else:
                        # URL fallback identities are journal deduplication
                        # keys, not OAI identifiers. Preserve the empty OAI
                        # field so the index continues to use its URL fallback.
                        if not identifier.startswith("url:"):
                            entry.setdefault("oai_identifier", identifier)
                        seen.add(identifier)
                        items.append(entry)

            progress.report(
                records_scanned,
                extra={
                    "kept": len(items),
                    "dropped": dropped.copy(),
                    "dropped_total": sum(dropped.values()),
                    "bytes_read": bytes_read,
                },
            )

    result = {
        "scanned": records_scanned,
        "kept": len(items),
        "dropped": dropped.copy(),
        "dropped_total": sum(dropped.values()),
        "bytes_read": bytes_read,
    }
    if stats is not None:
        stats.update(result)
    log.info(
        "journal read complete",
        extra={"event": "journal_read_completed", "extra_data": {"stage": "journal_read", **result}},
    )
    return items, seen


def _write_harvest_journal_snapshot(
    items: Sequence[dict],
    temp_dir: str | Path | None = None,
) -> None:
    """Compact the harvest journal to the corpus after an incremental sync.

    Sync can update and withdraw records independently of the harvest cursor.
    Keeping the journal in step prevents a later --harvest resume from restoring
    stale records or undoing those updates.
    """
    journal = harvest_paths(temp_dir)["journal"]
    lines: list[str] = []
    progress = ProgressReporter(
        "journal_snapshot", total=len(items), message="journal snapshot progress"
    )
    snapshot_done = 0

    def snapshot_progress() -> tuple[int, dict[str, object]]:
        return snapshot_done, {"records_written": snapshot_done}

    for position, item in progress.iterate(
        enumerate(items, start=1), snapshot_progress
    ):
        identifier = str(item.get("oai_identifier") or "").strip()
        if not identifier:
            raise ValueError(
                "Cannot snapshot the harvest journal: record at position "
                f"{position - 1} has no OAI identifier."
            )
        payload = dict(item)
        payload["_identifier"] = identifier
        lines.append(json.dumps(payload, ensure_ascii=False))
        snapshot_done = position
        progress.report(position, extra={"records_written": position})
    _write(journal, "".join(line + "\n" for line in lines))
