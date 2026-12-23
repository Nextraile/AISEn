"""The incremental index update from `refined.json`, with the mass-delete guard."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from common.device import concrete_dtype_name
from ..reporting import ProgressReporter
from ..support import settings
from ..support.paths import pipeline_paths
from . import chroma
from .ids import INDEX_ID_SCHEME, _corpus_fingerprint, _index_payload, _record_id
from .state import _existing_collection, _refined_filter_version
from .vectors import _encode_in_chunks

log = logging.getLogger("aisen.ingest")

# `--upsert` refuses to delete more than this share of the collection in one
# run unless `--allow-mass-delete` is passed.
MASS_DELETE_LIMIT = 0.10


def upsert_index(
    json_path: str | Path | None = None,
    db_path: str | None = None,
    batch_size: int | None = None,
    model=None,
    client=None,
    embed_chunk_size: int | None = None,
    stats: dict | None = None,
    allow_mass_delete: bool = False,
) -> int:
    """Bring an existing collection in line with the filter's `refined.json`.

    This is not incremental patching: it re-derives the whole corpus decision
    from `refined.json` and processes three kinds of row, keyed on the two
    hashes:

    * **new row** (`record_id` absent) → added and embedded;
    * **changed `content_hash`** → the embedded text changed → re-embedded;
    * **unchanged `content_hash`, changed `record_hash`** → metadata-only,
      updated without touching the vector.

    **It also deletes.** A record that becomes deleted or superseded leaves
    `refined.json`; an add-only loop would leave its vector in the collection
    forever. The deletion set and its guard are decided before the first write;
    after the add/change pass, every collection id absent from `refined.json`
    is deleted in one `collection.delete` per batch, and the post-condition
    `collection.count() == len(refined.json)` is asserted, not assumed.

    **Mass-deletion guard.** A truncated or mis-generated `refined.json` would
    otherwise wipe most of the index in one run. A deletion set over
    `MASS_DELETE_LIMIT` of the collection's size *before* this run's writes is
    decided before anything is written, so a refused run leaves the collection
    untouched; pass `allow_mass_delete` (`--allow-mass-delete`) only when the
    drop is intended.

    This path requires a collection created with the stable-ID scheme, by the
    same embedding model, with the same `filter_version` that wrote
    `refined.json`. Store a different one -- or none at all -- and it refuses,
    naming `--index`.
    """
    s = settings.get()
    if json_path is None:
        json_path = pipeline_paths().refined
    db_path = db_path if db_path is not None else s.db_path
    batch_size = batch_size if batch_size is not None else s.insert_batch_size
    data = None
    try:
        data = json.loads(Path(json_path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"{json_path} is missing: run --harvest first") from None
    except (OSError, ValueError) as error:
        raise ValueError(
            f"{json_path} cannot be read as JSON: {type(error).__name__}: {error}. "
            "Re-run --harvest to rebuild it."
        ) from None
    if not isinstance(data, list):
        raise ValueError(f"{json_path} must contain a JSON list of records.")

    model_name = s.model_name
    client = client or chroma.chromadb.PersistentClient(path=db_path)
    collection = _existing_collection(client)
    if collection is None:
        raise ValueError(
            "Chroma collection does not exist; run --index to build the "
            "stable-ID collection before using --upsert or --sync."
        )
    collection_metadata = collection.metadata or {}
    # The dtype the vectors will be written with. Resolved from config here so a
    # metadata-only run -- which never loads a model -- still records it; a run
    # that does load one replaces this with the dtype the loader actually used.
    # `build_device` is what the collection's vectors were made on, so an `auto`
    # request resolves the same way it did when the corpus was embedded.
    dtype_name = concrete_dtype_name(
        s.embed_dtype, collection_metadata.get("build_device") or "cpu"
    )
    if collection_metadata.get("embedding_model") != model_name:
        raise ValueError(
            "Chroma collection uses a different embedding model; run --index "
            "to rebuild it before using --upsert."
        )
    if collection_metadata.get("id_scheme") != INDEX_ID_SCHEME:
        raise ValueError(
            "Chroma collection still uses positional IDs; run --index once "
            "to migrate it to stable OAI record IDs before using --upsert."
        )
    if collection_metadata.get("hnsw:space") != "cosine":
        raise ValueError(
            "Chroma collection is not configured for cosine distance; run --index."
        )
    # The filter's version, read from the refined corpus itself, so a
    # `refined.json` produced by another ladder cannot be applied to a
    # collection built by this one. Checked in the order and style of the
    # refusals above; a collection written before this key existed refuses too.
    corpus_filter_version = _refined_filter_version(data)
    stored_filter_version = collection_metadata.get("filter_version")
    if stored_filter_version is None:
        raise ValueError(
            "Chroma collection does not record a filter_version; run --index "
            "to rebuild it from refined.json before using --upsert."
        )
    if stored_filter_version != corpus_filter_version:
        raise ValueError(
            f"Chroma collection was built by filter_version "
            f"{stored_filter_version!r} but {json_path} was written by "
            f"{corpus_filter_version!r}; run --index to rebuild it, or "
            "--filter to regenerate the corpus."
        )
    # The window is recorded by every build, so an absent key means a legacy
    # collection; the up-to-date gate in `--index` re-embeds it, and upsert
    # refuses it here for the same reason.
    stored_window = collection_metadata.get("embed_max_seq_length")
    if stored_window is None:
        raise ValueError(
            "Chroma collection does not record embed_max_seq_length; run --index "
            "to rebuild it before using --upsert."
        )
    if stored_window != s.embed_max_seq_length:
        raise ValueError(
            f"Chroma collection was built with embed_max_seq_length "
            f"{stored_window} but the config has {s.embed_max_seq_length}; "
            "run --index to rebuild it before using --upsert."
        )
    # An absent `embed_dtype` means unknown (a build handed a `model=` never
    # resolves one), so it is filled in after the updates; a present but
    # different value would write vectors at another precision.
    recorded_dtype = collection_metadata.get("embed_dtype")
    if recorded_dtype is not None and recorded_dtype != dtype_name:
        raise ValueError(
            f"Chroma collection was built with embed_dtype "
            f"{recorded_dtype!r} but EMBED_DTYPE resolves to "
            f"{dtype_name!r}; run --index to rebuild it before using --upsert."
        )

    prepared: list[tuple[str, str, dict]] = []
    seen: set[str] = set()
    keep_ids: set[str] = set()
    prepare_progress = ProgressReporter(
        "upsert", total=len(data), message="upsert preparation progress"
    )
    prepare_done = 0

    def prepare_snapshot() -> tuple[int, dict[str, object]]:
        return prepare_done, {"phase": "prepare"}

    with prepare_progress.heartbeat(prepare_snapshot):
        for position, item in enumerate(data, start=1):
            document, metadata = _index_payload(item)
            record_id = _record_id(item)
            if record_id in seen:
                raise ValueError(
                    "Harvest contains duplicate stable record identifiers; "
                    "refusing to upsert ambiguous OAI records."
                )
            seen.add(record_id)
            keep_ids.add(record_id)
            prepared.append((record_id, document, metadata))
            prepare_done = position
            prepare_progress.report(position, extra={"phase": "prepare"})

    corpus_fingerprint = _corpus_fingerprint([
        f"{record_id}:{metadata['record_hash']}"
        for record_id, _, metadata in prepared
    ], stage="upsert")
    if stats is not None:
        stats["corpus_hash"] = corpus_fingerprint

    # Deletion is part of upsert. A record that became deleted or superseded
    # leaves `refined.json`; without this pass its vector would stay in the
    # collection forever. The complete stored ID set is read here, before any
    # add, update, or delete, because the vanished rows are exactly the ones
    # `refined.json` does not name and the guard must see the collection as the
    # operator knows it.
    existing_ids = set(collection.get(include=[])["ids"])
    to_delete = sorted(existing_ids - keep_ids)
    deletion_count = len(to_delete)

    # Decided before a single write is issued: a truncated `refined.json` can
    # otherwise empty most of the index in one run, and a refused run must
    # leave the collection exactly as it was. The denominator is the size
    # before this run's writes, not after: the guard asks "what fraction of the
    # collection am I about to remove", which is a question about the
    # collection the operator has, not the one this run is building.
    if deletion_count and not allow_mass_delete:
        limit = MASS_DELETE_LIMIT * len(existing_ids)
        if deletion_count > limit:
            message = (
                f"--upsert would delete {deletion_count} of "
                f"{len(existing_ids)} records (over "
                f"{MASS_DELETE_LIMIT:.0%}); refusing. Re-run with "
                "--allow-mass-delete if the drop is intended."
            )
            log.error(
                "upsert refused: mass deletion",
                extra={"event": "index_mass_delete_refused", "extra_data": {
                    "deletion_count": deletion_count,
                    "collection_count": len(existing_ids),
                    "limit": MASS_DELETE_LIMIT,
                }},
            )
            raise ValueError(message)

    changed: list[tuple[str, str, dict]] = []
    metadata_only: list[tuple[str, dict]] = []
    unchanged = 0
    added = 0
    compare_progress = ProgressReporter(
        "upsert", total=len(prepared), message="upsert comparison progress"
    )
    compare_done = 0

    def compare_snapshot() -> tuple[int, dict[str, object]]:
        return compare_done, {
            "phase": "compare",
            "unchanged": unchanged,
            "metadata_only": len(metadata_only),
            "changed": len(changed),
        }

    with compare_progress.heartbeat(compare_snapshot):
        for start in range(0, len(prepared), batch_size):
            window = prepared[start : start + batch_size]
            existing = collection.get(
                ids=[record_id for record_id, _, _ in window],
                include=["metadatas"],
            )
            stored = dict(zip(existing.get("ids", []), existing.get("metadatas", [])))
            for record_id, document, metadata in window:
                previous = stored.get(record_id) or {}
                if previous.get("record_hash") == metadata["record_hash"]:
                    unchanged += 1
                elif previous.get("content_hash") == metadata["content_hash"]:
                    metadata_only.append((record_id, metadata))
                else:
                    # Stored IDs distinguish absent rows from empty metadata.
                    if record_id not in stored:
                        added += 1
                    changed.append((record_id, document, metadata))
            compare_done = start + len(window)
            compare_progress.report(
                compare_done,
                extra={"phase": "compare", "unchanged": unchanged,
                       "metadata_only": len(metadata_only), "changed": len(changed)},
            )

    metadata_progress = ProgressReporter(
        "upsert", total=len(metadata_only), message="upsert metadata progress"
    )
    metadata_done = 0

    def metadata_snapshot() -> tuple[int, dict[str, object]]:
        return metadata_done, {"phase": "metadata_update"}

    with metadata_progress.heartbeat(metadata_snapshot):
        for start in range(0, len(metadata_only), batch_size):
            window = metadata_only[start : start + batch_size]
            collection.update(
                ids=[record_id for record_id, _ in window],
                metadatas=[metadata for _, metadata in window],
            )
            metadata_done = start + len(window)
            metadata_progress.report(
                metadata_done, extra={"phase": "metadata_update"}
            )

    if changed:
        if model is None:
            loaded = chroma.load_embedding_model(
                model_name,
                requested_device=s.embed_device,
                requested_dtype=s.embed_dtype,
                max_seq_length=s.embed_max_seq_length,
            )
            model = loaded.model
            device = loaded.device
            # The resolved fact replaces what was computed from config above.
            dtype_name = loaded.dtype
            window = loaded.window
            if stats is not None:
                stats["device"] = device
                stats["embed_dtype"] = dtype_name
                stats["embed_max_seq_length"] = s.embed_max_seq_length
                stats["model_window"] = list(window)
            log.info(
                "embedding device",
                extra={"event": "embedding_device_resolved", "extra_data": {
                    "requested": s.embed_device,
                    "device": device,
                    "dtype": dtype_name,
                    "max_seq_length": window[0],
                    "max_position_embeddings": window[1],
                }},
            )

        vectors = _encode_in_chunks(
            model,
            [document for _, document, _ in changed],
            chunk_size=embed_chunk_size,
        )
        upsert_progress = ProgressReporter(
            "upsert", total=len(changed), message="upsert vector progress"
        )
        upsert_done = 0

        def upsert_snapshot() -> tuple[int, dict[str, object]]:
            return upsert_done, {"phase": "vector_upsert"}

        with upsert_progress.heartbeat(upsert_snapshot):
            for start in range(0, len(changed), batch_size):
                window = changed[start : start + batch_size]
                collection.upsert(
                    ids=[record_id for record_id, _, _ in window],
                    embeddings=vectors[start : start + len(window)],
                    metadatas=[metadata for _, _, metadata in window],
                    documents=[document for _, document, _ in window],
                )
                upsert_done = start + len(window)
                upsert_progress.report(
                    upsert_done, extra={"phase": "vector_upsert"}
                )

    delete_progress = ProgressReporter(
        "upsert", total=deletion_count, message="upsert deletion progress"
    )
    delete_done = 0

    def delete_snapshot() -> tuple[int, dict[str, object]]:
        return delete_done, {"phase": "delete"}

    with delete_progress.heartbeat(delete_snapshot):
        for start in range(0, len(to_delete), batch_size):
            window = to_delete[start : start + batch_size]
            collection.delete(ids=window)
            delete_done = start + len(window)
            delete_progress.report(delete_done, extra={"phase": "delete"})

    # Nothing about the row count is assumed: the corpus is `refined.json`, so
    # the collection must hold exactly one row per record in it.
    expected_count = len(data)
    actual_count = collection.count()
    if actual_count != expected_count:
        raise ValueError(
            f"upsert post-condition failed: collection holds {actual_count} "
            f"records but {json_path} has {expected_count}. The collection is "
            "now inconsistent with the corpus; run --index to rebuild it."
        )

    # Keep the full-index fast path accurate after an incremental update.
    # This is written only after every metadata/vector operation has succeeded.
    # Chroma *replaces* the metadata map, so the whole dict is passed: a partial
    # one would erase `hnsw:space`, `embedding_model` and the rest. The write is
    # skipped when nothing about it would change. The dtype guard above refuses
    # a different recorded dtype, so this only fills an absent one and cannot
    # overwrite a collection built at another precision.
    updated_metadata = {**collection_metadata, "corpus_hash": corpus_fingerprint}
    if updated_metadata.get("embed_dtype") != dtype_name:
        updated_metadata["embed_dtype"] = dtype_name
    if updated_metadata != (collection.metadata or {}):
        collection.modify(metadata=updated_metadata)

    if stats is not None:
        stats.update({
            "updated": len(changed) + len(metadata_only),
            "reembedded": len(changed),
            "metadata_updated": len(metadata_only),
            "unchanged": unchanged,
            "added": added,
            "deleted": deletion_count,
            "documents": collection.count(),
        })
    log.info(
        "index upsert complete",
        extra={"event": "index_upsert_completed", "extra_data": {
            "updated": len(changed) + len(metadata_only),
            "reembedded": len(changed),
            "metadata_updated": len(metadata_only),
            "unchanged": unchanged,
            "added": added,
            "deleted": deletion_count,
            "documents": collection.count(),
        }},
    )
    return len(changed) + len(metadata_only)
