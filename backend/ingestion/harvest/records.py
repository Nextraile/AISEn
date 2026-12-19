"""The raw `harvested.jsonl` record shape and its Dublin Core mapping."""

from __future__ import annotations

import hashlib
import json
from typing import Iterable

# The state file must say which pipeline wrote it. A state from the old
# filtered-corpus harvest counts kept records and cannot be reconciled with a
# raw artifact, so it is refused instead of guessed at.
STATE_SCHEMA = "harvested-v1"

# The repository has no date for this record. Data, not a message, and shown to
# users, so it stays Indonesian. Retained for `index.py`, which still reads it.
UNKNOWN_DATE = "Tanggal tidak diketahui"

# The fifteen Dublin Core elements `oai_dc` may carry, in schema order. Every
# record's `dc` object has exactly these keys; an absent element is `[]`.
DC_FIELDS = (
    "title", "creator", "subject", "description", "publisher", "contributor",
    "date", "type", "format", "identifier", "source", "language", "relation",
    "coverage", "rights",
)


# ---- helpers ---------------------------------------------------------------
def _as_list(value) -> list[str]:
    """OAI fields are usually lists, but tolerate a bare string/None.

    Empty entries are dropped. A record can carry an empty ``<dc:creator/>``,
    which arrives as ``None`` inside the list; ``", ".join(...)`` on that raises
    TypeError and aborts the whole index build.
    """
    if value is None:
        return []
    values = [value] if isinstance(value, str) else list(value)

    cleaned: list[str] = []
    for entry in values:
        text = "" if entry is None else str(entry).strip()
        if text:
            cleaned.append(text)
    return cleaned


def _first(value, default: str = "") -> str:
    values = _as_list(value)
    return values[0] if values else default


def _dc_sha256(dc: dict, deleted: bool) -> str:
    """Hash the verbatim `dc` payload and the tombstone flag.

    This is the hidden-edit detector: it is computable from a raw
    `harvested.jsonl` line alone, so a full sync can compare two snapshots
    without the embedded document or refined metadata.
    """
    payload = json.dumps(
        {"dc": dc, "deleted": deleted},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _dublin_core(metadata: dict) -> dict:
    """The verbatim `oai_dc` mapping: every element a list, absent ones empty."""
    return {field: _as_list(metadata.get(field)) for field in DC_FIELDS}


def _harvested_record(
    *,
    oai_identifier: str,
    oai_datestamp: str,
    deleted: bool,
    sets: list[str],
    receipt_index: int,
    page_sha256: str,
    dc: dict,
) -> dict:
    """One `harvested.jsonl` line. No derived fields, no mapping."""
    return {
        "oai_identifier": oai_identifier,
        "oai_datestamp": oai_datestamp,
        "deleted": deleted,
        "sets": sets,
        "receipt_index": receipt_index,
        "page_sha256": page_sha256,
        "dc_sha256": _dc_sha256(dc, deleted),
        "dc": dc,
    }


def _harvested_lines(records: Iterable[dict]) -> str:
    """Serialize records as JSONL. One object per line, in the order given."""
    return "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
