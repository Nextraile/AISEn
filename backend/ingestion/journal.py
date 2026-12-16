"""The stage-1 artifact reader.

`_read_harvested` sits here because both stage 1 and its sync read
`harvested.jsonl`. Durable writes live in `support/durable.py`.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from .reporting import ProgressReporter

log = logging.getLogger("aisen.ingest")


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
    `receipt_index`.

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
