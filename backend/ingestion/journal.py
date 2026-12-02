"""Durable writes and the harvest journal.

`_atomic_write` lives here rather than beside one of its consumers because the
harvest stage and the incremental sync stage both need it, and naming the module
after either would force the other to import across a responsibility boundary.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Sequence

from .paths import harvest_paths


def _atomic_write(path: Path, text: str) -> None:
    """Replace `path` in one step, so a crash never leaves it half-written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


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


def _read_journal(path: Path) -> tuple[list[dict], set[str]]:
    """Rebuild the record list from the journal, dropping duplicated identifiers.

    A page is appended before the cursor advances, so an interrupted run can
    leave a page that the cursor will fetch again. Dedup by the OAI identifier
    makes replay harmless and keeps the document order identical.
    """
    items: list[dict] = []
    seen: set[str] = set()
    try:
        handle = path.open("r", encoding="utf-8")
    except OSError:
        return items, seen
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                # A torn final line from a hard kill: the cursor is authoritative.
                continue
            identifier = entry.pop("_identifier", "")
            if identifier and identifier in seen:
                continue
            if identifier:
                # Older journals kept the OAI identifier only in this private
                # field; restore it to the public harvest output on resume.
                entry.setdefault("oai_identifier", identifier)
            seen.add(identifier)
            items.append(entry)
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
    for position, item in enumerate(items):
        identifier = str(item.get("oai_identifier") or "").strip()
        if not identifier:
            raise ValueError(
                "Cannot snapshot the harvest journal: record at position "
                f"{position} has no OAI identifier."
            )
        payload = dict(item)
        payload["_identifier"] = identifier
        lines.append(json.dumps(payload, ensure_ascii=False))
    _write(journal, "".join(line + "\n" for line in lines))
