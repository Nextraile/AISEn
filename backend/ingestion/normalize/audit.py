"""The keyword layout audit: reports what the disabled keyword rule would cut."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from ..harvest.records import _first
from .rules import _keyword_span

log = logging.getLogger("aisen.ingest")


# ---- keyword audit ---------------------------------------------------------
def audit_keyword_layouts(
    source_path: str | Path, sample: int = 200
) -> dict[str, int]:
    """Report the keyword layouts in the first `sample` raw records.

    A reporting tool, not a stage: it reads the harvested records (or any file
    with the same `dc` shape) and groups those carrying a keyword marker by
    observed layout -- (a) keywords end the abstract, (b) an English abstract
    follows the line boundary, (c) keywords start the abstract or a block sits
    mid-text, (d) the fallback where neither a newline nor a `.` follows. It
    never edits an artifact and never enables the rule.
    """
    counts = {"a": 0, "b": 0, "c": 0, "d": 0, "none": 0}
    seen = 0
    with Path(source_path).open("r", encoding="utf-8") as handle:
        for line in handle:
            if seen >= sample:
                break
            stripped = line.strip()
            if not stripped:
                continue
            seen += 1
            record = json.loads(stripped)
            text = _first((record.get("dc") or {}).get("description")) or (
                record.get("description") or ""
            )
            span = _keyword_span(text)
            counts["none" if span is None else span[2]] += 1
    log.info(
        "keyword layout audit",
        extra={"event": "normalize_keyword_audit", "extra_data": {
            "stage": "normalize_audit", "sample": seen, **counts,
        }},
    )
    return {"sample": seen, **counts}
