"""The full (re)build of the Chroma collection from `refined.json`."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from common.device import concrete_dtype_name
from ..filter.version import filter_version
from ..reporting import ProgressReporter, _utc_now
from ..support import settings
from ..support.paths import index_state_path, pipeline_paths
from . import chroma
from .backup import _backup_before_build
from .ids import INDEX_ID_SCHEME, _corpus_fingerprint, _index_payload, _record_id
from .state import (
    _existing_collection, _load_index_state, _resumable_stored_ids,
    _write_index_state,
)
from .vectors import _cached_vectors, _clear_vectors, _encode_in_chunks

log = logging.getLogger("aisen.ingest")


def build_index(
    json_path: str | Path | None = None,
    db_path: str | None = None,
    batch_size: int | None = None,
    model=None,
    client=None,
    embed_chunk_size: int | None = None,
    fresh: bool = False,
    temp_dir: str | Path | None = None,
    stats: dict | None = None,
    backup: bool = True,
) -> int:
    """(Re)build the Chroma collection from the filter's `refined.json`.

    The source is stage 3's `refined.json` — the kept records, already carrying
    `title_normalized` and `description_normalized` — not the pre-filter corpus.
    `json_path` still overrides it, which is how the tests inject a corpus.

    Resumable, in two phases recorded in `data/temp/index_state.json`:

    * `encoding` -- the vectors are being produced. Finished chunks are kept in
      `data/temp/index_vectors.npy`, so an interrupted embedding run continues
      from the last complete chunk instead of starting the model again;
    * `building` -- the vectors are being inserted. Rows already in the
      collection are read back and skipped, so an interrupted insert resumes
      without re-embedding anything.

    A resume is only allowed when the state names the same ordered set of
    stable record IDs and metadata hashes, and the same model. Anything else --
    including `--fresh` -- deletes the collection and starts over, preventing
    vectors cached for one harvest from being attached to another record.

    A completed build leaves no resume state behind, so the collection's own
    `corpus_hash` metadata answers "which corpus is in here". When it matches
    and the row count is the whole corpus, the build returns without loading
    the model at all: re-harvesting unchanged data no longer re-embeds 48k
    abstracts.

    `model` and `client` are injectable for tests. `stats`, when given, receives
    `device`, the concrete device the model was loaded on, so the run summary
    can record whether an encode took three minutes or forty.

    Before the existing collection is touched, `data/vector_db` is copied to
    `data/backups/<utc>/` and the copy is verified. `backup=False`
    skips that, which is what the tests use: they never write a real database.
    """
    s = settings.get()
    if json_path is None:
        json_path = pipeline_paths(temp_dir).refined
    db_path = db_path if db_path is not None else s.db_path
    batch_size = batch_size if batch_size is not None else s.insert_batch_size
    source = Path(json_path)
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"{json_path} is missing: run --harvest first") from None
    except (OSError, ValueError) as error:
        raise ValueError(
            f"{json_path} cannot be read as JSON: {type(error).__name__}: {error}. "
            "Re-run --harvest to rebuild it."
        ) from None
    if not data:
        raise ValueError(
            f"{json_path} is empty: the filter kept no records, so there is "
            "nothing to index. Check the ladder counts with --status; re-run "
            "--filter only if the harvest or normalization is wrong."
        )

    model_name = s.model_name
    state_path = index_state_path(temp_dir)
    cache_path = state_path.parent / "index_vectors.npy"

    documents, metadatas, ids = [], [], []
    prepare_progress = ProgressReporter(
        "index", total=len(data), message="index preparation progress"
    )
    prepare_done = 0

    def prepare_snapshot() -> tuple[int, dict[str, object]]:
        return prepare_done, {"phase": "prepare"}

    with prepare_progress.heartbeat(prepare_snapshot):
        for idx, item in enumerate(data, start=1):
            document, metadata = _index_payload(item)
            documents.append(document)
            metadatas.append(metadata)
            ids.append(_record_id(item))
            prepare_done = idx
            prepare_progress.report(idx, extra={"phase": "prepare"})

    if len(set(ids)) != len(ids):
        raise ValueError(
            "Harvest contains duplicate stable record identifiers; "
            "refusing to index ambiguous OAI records."
        )

    # Built once, then both hashed and embedded: `documents` is exactly what the
    # vectors are computed from, and the fingerprint only needs that.
    fingerprint = _corpus_fingerprint([
        f"{record_id}:{metadata['record_hash']}"
        for record_id, metadata in zip(ids, metadatas)
    ], stage="index")
    if stats is not None:
        stats["corpus_hash"] = fingerprint

    previous = None if fresh else _load_index_state(state_path)
    if fresh:
        _clear_vectors(cache_path)
        state_path.unlink(missing_ok=True)

    document_count = len(ids)

    # Phase 2 decides what still has to happen, so ask it before encoding: on a
    # `building`-phase resume the rows already in the collection never need a
    # vector again, and encoding them would waste the longest stage.
    client = client or chroma.chromadb.PersistentClient(path=db_path)

    # A finished build leaves no resume state, only the collection, so the
    # durable record of "which corpus is in here" is the collection's own
    # metadata. Same corpus and the same row count means there is nothing to do
    # at all: the expensive stage is skipped without loading the model.
    collection = _existing_collection(client)
    # Chroma returns `None` metadata for a collection created without any.
    metadata = (collection.metadata if collection is not None else None) or {}
    if (
        collection is not None
        and not fresh
        and metadata.get("hnsw:space") == "cosine"
        and metadata.get("embedding_model") == model_name
        and metadata.get("id_scheme") == INDEX_ID_SCHEME
        and metadata.get("corpus_hash") == fingerprint
        # The dtype is recorded as the concrete name the build loaded, so an
        # `auto` run on a GPU (`float16`) is not mistaken for one on the CPU
        # (`float32`). Resolving it from config keeps the fast path torch-free;
        # an absent `build_device` is read as `cpu`, which is what a collection
        # written before this key existed was built on. A collection written
        # from a caller-supplied model records no dtype, and the recorded key
        # being absent means "unknown", not "mismatched" -- the same reading
        # `/ready` gives it. Legacy collections still rebuild: their missing
        # `embed_max_seq_length` fails the comparison below.
        and (
            metadata.get("embed_dtype") is None
            or metadata.get("embed_dtype")
            == concrete_dtype_name(
                s.embed_dtype, metadata.get("build_device") or "cpu"
            )
        )
        # The window is compared as recorded: a legacy collection without the
        # key never matches, so it rebuilds instead of serving vectors truncated
        # at a window this run no longer uses.
        and metadata.get("embed_max_seq_length") == s.embed_max_seq_length
        and collection.count() == document_count
    ):
        log.info(
            "index up to date",
            extra={"event": "index_up_to_date", "extra_data": {"documents": document_count}},
        )
        # A crashed build can leave resume state behind while the collection
        # already matches; drop it so a later run cannot resume against a
        # build that is in fact complete.
        _clear_vectors(cache_path)
        state_path.unlink(missing_ok=True)
        if stats is not None:
            stats["added"] = 0
        return document_count

    # Something is about to be written to the live database. Copy it aside
    # first, and verify the copy, so a failed build never leaves one copy of
    # the index. The tests pass `backup=False`: they write no
    # real database and must not walk into the host's `data/`.
    if backup:
        _backup_before_build(db_path)

    stored = _resumable_stored_ids(
        client,
        fingerprint=fingerprint,
        state=previous,
        fresh=fresh,
        model_name=model_name,
        embed_dtype=s.embed_dtype,
        embed_max_seq_length=s.embed_max_seq_length,
    )
    todo = [index for index, doc_id in enumerate(ids) if doc_id not in stored]
    # `todo` is exactly the set of rows this run inserts into the collection, so
    # it is what `documents_added` reports. Rows served from the vector cache are
    # still inserted, so this counts them too -- which is why it is not
    # `len(wanted)`.
    if stats is not None:
        stats["added"] = len(todo)

    log.info(
        "embedding",
        extra={"event": "embedding_started", "extra_data": {
            "documents": len(todo),
            "chunk": embed_chunk_size or s.embed_chunk_size,
            "batch": s.embed_batch_size,
        }},
    )

    # The vector cache is valid whenever it was written for this exact ordered
    # record set and model. Its rows align with this build's ordered ID list;
    # the fingerprint prevents vectors from another harvest being reused.
    cached: list[list[float]] = []
    state_matches = previous is not None and (
        previous.get("fingerprint"),
        previous.get("model"),
    ) == (fingerprint, model_name)
    if state_matches:
        cached = _cached_vectors(cache_path, document_count)
        if cached:
            log.info(
                "embed resume",
                extra={"event": "resume", "extra_data": {
                    "stage": "embedding",
                    "done": len(cached),
                    "total": document_count,
                    "percent": 100.0 * len(cached) / document_count if document_count else None,
                    "rate_per_s": None,
                    "eta_s": None,
                    "reused": len(cached),
                }},
            )
    else:
        _clear_vectors(cache_path)

    # Device, dtype and window are only known when this run loads the model, so
    # they start unset: a caller that passes `model` in (the tests do) leaves
    # them as None, and the metadata keys that record them are omitted.
    device: str | None = None
    dtype_name: str | None = None
    window: tuple[int | None, int | None] = (None, None)
    if model is None:
        loaded = chroma.load_embedding_model(
            model_name,
            requested_device=s.embed_device,
            requested_dtype=s.embed_dtype,
            max_seq_length=s.embed_max_seq_length,
        )
        model = loaded.model
        device = loaded.device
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

    # Phase 1: produce the vectors that are still missing.
    #
    # The cache always holds a prefix of the corpus (`doc_0`, `doc_1`, ...), so
    # it composes with `todo`: rows in the cache but already stored are dropped,
    # and rows past the cache are encoded. That keeps one rule for both kinds of
    # resume instead of two.
    cached_rows = len(cached)
    vectors: dict[int, list[float]] = {
        index: cached[index] for index in todo if index < cached_rows
    }
    wanted = [index for index in todo if index >= cached_rows]

    if wanted:
        _write_index_state(
            state_path,
            {
                "phase": "encoding",
                "fingerprint": fingerprint,
                "model": model_name,
                "embed_dtype": s.embed_dtype,
                "max_seq_length": s.embed_max_seq_length,
                "target": document_count,
                "updated_at": _utc_now(),
            },
        )
        encoded = _encode_in_chunks(
            model,
            [documents[index] for index in wanted],
            embed_chunk_size,
            cache_path,
            progress_offset=cached_rows,
            progress_total=document_count,
        )
        vectors.update(dict(zip(wanted, encoded)))
    embeddings = vectors

    # Phase 2: insert. Creating the collection is done before the phase is
    # recorded, so a crash between the two reads as "nothing to resume from"
    # rather than as a build whose rows are claimed to exist.
    collection_metadata = {
        "hnsw:space": "cosine",
        "embedding_model": model_name,
        "id_scheme": INDEX_ID_SCHEME,
        "corpus_hash": fingerprint,
        # The filter's version, so `--upsert` can refuse a collection built
        # from a different ladder than the `refined.json` it is given.
        "filter_version": filter_version(),
        # The requested window is always recorded, so the up-to-date gate can
        # compare it without a model in hand. `0` means "the model's own".
        "embed_max_seq_length": s.embed_max_seq_length,
    }
    # What the build actually used. Only known when this run loaded the model,
    # and only recorded on the build that creates the collection:
    # `get_or_create` leaves an existing collection's metadata alone. Chroma
    # rejects None, so a key whose value is unknown is omitted rather than
    # stored empty.
    if device:
        collection_metadata["build_device"] = device
    if dtype_name:
        collection_metadata["embed_dtype"] = dtype_name
    if window[0] is not None:
        collection_metadata["model_max_seq_length"] = window[0]
    if window[1] is not None:
        collection_metadata["model_max_position_embeddings"] = window[1]
    collection = client.get_or_create_collection(
        name=s.collection_name,
        metadata=collection_metadata,
    )
    _write_index_state(
        state_path,
        {
            "phase": "building",
            "fingerprint": fingerprint,
            "model": model_name,
            "embed_dtype": s.embed_dtype,
            "max_seq_length": s.embed_max_seq_length,
            "target": document_count,
            "updated_at": _utc_now(),
        },
    )

    store_progress = ProgressReporter(
        "index", total=document_count, start_done=len(stored),
        message="index storage progress",
    )
    store_done = len(stored)

    def store_snapshot() -> tuple[int, dict[str, object]]:
        return store_done, {"phase": "storage"}

    with store_progress.heartbeat(store_snapshot):
        for start in range(0, len(todo), batch_size):
            window = todo[start : start + batch_size]
            collection.add(
                ids=[ids[index] for index in window],
                embeddings=[embeddings[index] for index in window],
                metadatas=[metadatas[index] for index in window],
                documents=[documents[index] for index in window],
            )
            store_done = len(stored) + start + len(window)
            store_progress.report(store_done, extra={"phase": "storage"})

    total = collection.count()
    # The corpus is in the collection now: the cache and the marker have done
    # their job, and leaving them behind would let a later run resume against a
    # build that already finished.
    _clear_vectors(cache_path)
    state_path.unlink(missing_ok=True)
    log.info("index complete", extra={"event": "index_completed", "extra_data": {"documents": total, "metadata": collection.metadata}})
    return total
