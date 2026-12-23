"""The resumable index state and the collection lookups that read it."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Sequence

from ..support import durable, settings
from . import chroma
from .ids import INDEX_ID_SCHEME

log = logging.getLogger("aisen.ingest")


def _load_index_state(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        log.warning(
            "index resume state unreadable",
            extra={"extra_data": {
                "path": path,
                "reason": "{}: {}".format(type(error).__name__, error),
            }},
        )
        return None


def _write_index_state(path: Path, payload: dict) -> None:
    durable._atomic_write(path, json.dumps(payload, indent=2) + "\n")


def _resumable_stored_ids(
    client,
    *,
    fingerprint: str,
    state: dict | None,
    fresh: bool,
    model_name: str,
    embed_dtype: str | None = None,
    embed_max_seq_length: int | None = None,
) -> set[str]:
    """The ids already in the collection, if this build may continue from them.

    Returns an empty set when the collection must be rebuilt from scratch, and
    in that case also deletes it, so the caller only has to add what it is
    told is missing. Resuming is legitimate only when a previous build of the
    *same* corpus with the *same* model, dtype and window was interrupted: any
    other state means the collection is a complete answer to a different
    question, and half its vectors were computed under other settings.
    """
    s = settings.get()
    if fresh or state is None or state.get("phase") != "building":
        try:
            client.delete_collection(name=s.collection_name)
        except chroma.chromadb.errors.NotFoundError:
            pass  # first build: there is nothing to replace
        return set()

    settings_changed = (
        embed_dtype is not None and state.get("embed_dtype") != embed_dtype
    ) or (
        embed_max_seq_length is not None
        and state.get("max_seq_length") != embed_max_seq_length
    )
    if (
        state.get("fingerprint") != fingerprint
        or state.get("model") != model_name
        or settings_changed
    ):
        log.info(
            "index restart",
            extra={"event": "index_resume_restarted", "extra_data": {
                "reason": (
                    "corpus, model, dtype or window changed since the partial "
                    "build"
                ),
                "started_with": state.get("fingerprint"),
                "now": fingerprint,
            }},
        )
        try:
            client.delete_collection(name=s.collection_name)
        except chroma.chromadb.errors.NotFoundError:
            pass
        return set()

    collection_metadata = {
        "hnsw:space": "cosine",
        "embedding_model": s.model_name,
        "id_scheme": INDEX_ID_SCHEME,
        "corpus_hash": fingerprint,
        # Only a build that loaded a model knows these, and only the values it
        # actually used. Chroma rejects None, so an unknown one is omitted.
        "embed_max_seq_length": s.embed_max_seq_length,
    }
    if embed_dtype:
        collection_metadata["embed_dtype"] = embed_dtype
    collection = client.get_or_create_collection(
        name=s.collection_name,
        metadata=collection_metadata,
    )
    stored = set(collection.get(include=[])["ids"])
    target = state.get("target")
    log.info(
        "index resume",
        extra={"event": "resume", "extra_data": {
            "stage": "index",
            "done": len(stored),
            "total": target,
            "percent": 100.0 * len(stored) / target if target else None,
            "rate_per_s": None,
            "eta_s": None,
            "reused": len(stored),
        }},
    )
    return stored


def _existing_collection(client):
    """The collection if it is already there, else `None`.

    Reading it back is not the same as `get_or_create_collection`: asking for
    the metadata must not create an empty collection as a side effect, or a
    first build would look like it had something to resume from.
    """
    try:
        return client.get_collection(name=settings.get().collection_name)
    except chroma.chromadb.errors.NotFoundError:
        return None


def _refined_filter_version(data: Sequence[dict]) -> str:
    """The `filter_version` `refined.json` was written by, from its first element.

    Every element of one filter run carries the same value, so the first
    is the corpus's version. An element without one is refused rather than
    defaulted: a corpus that cannot name its ladder cannot be gated. An empty
    corpus is a legal ladder outcome (the filter kept nothing), so it is named
    as that rather than as a missing version.
    """
    first = data[0] if data else None
    version = str((first or {}).get("filter_version") or "")
    if not version:
        if not data:
            raise ValueError(
                "refined.json is empty: the filter kept no records, so there "
                "is nothing to upsert. Check the ladder counts with --status; "
                "re-run --filter only if the harvest or normalization is wrong."
            )
        raise ValueError(
            "refined.json carries no filter_version; regenerate it with "
            "--filter before using --upsert."
        )
    return version
