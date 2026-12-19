"""Stable record IDs, the embedded payload, and the corpus fingerprint."""

from __future__ import annotations

import hashlib
import json
from typing import Sequence

from ..harvest.records import UNKNOWN_DATE, _as_list, _first
from ..reporting import ProgressReporter

INDEX_ID_SCHEME = "oai-sha256-v1"

# ---- index -----------------------------------------------------------------
def _record_id(item: dict) -> str:
    """Return a stable Chroma ID from an OAI identifier or document URL.

    Records without either stable identity are rejected; list position must
    never determine a persistent index ID.
    """
    identifier = str(item.get("oai_identifier") or "").strip()
    url = str(item.get("url") or "").strip()
    if identifier:
        identity = f"oai:{identifier}"
    elif url:
        identity = f"url:{url}"
    else:
        raise ValueError(
            "Cannot create a stable record ID: record has no OAI identifier "
            "or document URL."
        )
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return f"record_{digest}"


def _index_payload(item: dict) -> tuple[str, dict]:
    """Build the exact text and Chroma metadata for one refined record.

    The embedded document is built from `title_normalized` and
    `description_normalized` — what the filter stage converged — joined by the
    same `". "` separator the original `"{title}. {description}"` form used, so
    the embedded text is the normalized pair and nothing else. The metadata
    keeps the **original** `title` and `description`: the UI and the citations
    show what the source published, never the converged copy.

    Because `content_hash` hashes `document`, it automatically covers the
    normalized text: a normalization change re-embeds. `record_hash` hashes the
    document *and* the metadata, so a display-only edit of `title` or
    `description` changes `record_hash` alone and is a metadata-only upsert.

    Both normalized fields are **required**: `refined.json` is stage 3's output
    and always carries them. A missing one means the file is malformed, so this
    raises `ValueError` naming the record, rather than falling back to the
    original text — a silent fallback would embed exactly the text this stage
    exists to replace.
    """
    try:
        title = item["title_normalized"]
        description = item["description_normalized"]
    except KeyError as error:
        raise ValueError(
            f"refined.json record {item.get('oai_identifier') or '<no identifier>'} "
            f"has no {error.args[0]!r}: it was not written by the filter stage. "
            "Regenerate it with --filter."
        ) from None
    document = f"{title}. {description}"
    metadata = {
        "title": item["title"],
        "creators": ", ".join(_as_list(item.get("creators"))),
        "url": item.get("url", ""),
        "description": item["description"],
        "date": _first(item.get("date"), UNKNOWN_DATE),
        "oai_identifier": str(item.get("oai_identifier") or ""),
        "oai_datestamp": str(item.get("oai_datestamp") or ""),
        # Raw Dublin Core from stage 3, joined with the same ", " as `creators`
        # because Chroma metadata values must be scalars, never lists.
        "dc_type": ", ".join(_as_list(item.get("dc_type"))),
        "dc_subject": ", ".join(_as_list(item.get("dc_subject"))),
        "dc_language": ", ".join(_as_list(item.get("dc_language"))),
        "dc_publisher": ", ".join(_as_list(item.get("dc_publisher"))),
        "sets": ", ".join(_as_list(item.get("sets"))),
    }
    metadata["content_hash"] = hashlib.sha256(
        document.encode("utf-8")
    ).hexdigest()
    fingerprint_input = json.dumps(
        {"document": document, "metadata": metadata},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    metadata["record_hash"] = hashlib.sha256(
        fingerprint_input.encode("utf-8")
    ).hexdigest()
    return document, metadata


def _corpus_fingerprint(
    documents: Sequence[str], *, stage: str = "index"
) -> str:
    """Fingerprint ordered IDs and hashes, with progress for large corpora."""
    digest = hashlib.sha256()
    progress = ProgressReporter(
        stage, total=len(documents), message=f"{stage} fingerprint progress"
    )
    hashed = 0

    def hash_snapshot() -> tuple[int, dict[str, object]]:
        return hashed, {"records_hashed": hashed}

    for position, text in progress.iterate(
        enumerate(documents, start=1), hash_snapshot
    ):
        digest.update(text.encode("utf-8"))
        digest.update(b"\x00")
        hashed = position
        progress.report(position, extra={"records_hashed": position})
    return digest.hexdigest()
