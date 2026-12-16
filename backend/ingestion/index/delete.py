"""Explicit deletion of withdrawn or invalid OAI records from the index."""

from __future__ import annotations

from typing import Sequence

from ..reporting import ProgressReporter
from ..support import settings
from . import chroma
from .ids import INDEX_ID_SCHEME, _record_id


def delete_index_records(
    oai_identifiers: Sequence[str],
    db_path: str | None = None,
    client=None,
) -> int:
    """Remove explicitly withdrawn/invalid OAI records from the stable-ID index."""
    s = settings.get()
    db_path = db_path if db_path is not None else s.db_path
    identifiers = sorted({str(value).strip() for value in oai_identifiers if str(value).strip()})
    if not identifiers:
        return 0

    client = client or chroma.chromadb.PersistentClient(path=db_path)
    try:
        collection = client.get_collection(name=s.collection_name)
    except chroma.chromadb.errors.NotFoundError:
        return 0
    metadata = collection.metadata or {}
    if metadata.get("id_scheme") != INDEX_ID_SCHEME:
        raise ValueError(
            "Chroma collection still uses positional IDs; run --index once "
            "before deleting records with --sync."
        )
    if metadata.get("embedding_model") != s.model_name:
        raise ValueError(
            "Chroma collection uses a different embedding model; run --index "
            "before deleting records with --sync."
        )

    batch_size = max(1, s.insert_batch_size)
    progress = ProgressReporter(
        "sync", total=len(identifiers), message="index deletion progress"
    )
    removed = 0
    done = 0

    def deletion_snapshot() -> tuple[int, dict[str, object]]:
        return done, {"requested": done, "deleted": removed}

    with progress.heartbeat(deletion_snapshot):
        for start in range(0, len(identifiers), batch_size):
            window = identifiers[start : start + batch_size]
            ids = [
                _record_id({"oai_identifier": identifier})
                for identifier in window
            ]
            existing = collection.get(ids=ids, include=[])
            present_ids = existing.get("ids", [])
            if present_ids:
                collection.delete(ids=present_ids)
                removed += len(present_ids)
            done = start + len(window)
            progress.report(
                done,
                extra={"requested": done, "deleted": removed},
            )
    return removed
