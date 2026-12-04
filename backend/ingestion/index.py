"""Chroma index: stable record IDs, the resumable build, upsert, and query.

Split out of `ingest.py`. This module owns everything that reads or writes the
Chroma collection: the stable-ID scheme, the corpus fingerprint, the resume
state, the vector cache, and the four entry points `build_index`,
`upsert_index`, `delete_index_records` and `query_demo`.

Three names are resolved through the `ingest` module on purpose, so a
`monkeypatch.setattr(ingest, ...)` still reaches the code that moved:

* `_atomic_write` -- via `journal._write`, which resolves the name on the
  `ingest` module at call time; `tests/test_ingest.py` substitutes it directly.
* `resolve_device` -- resolved from the `ingest` module at the site that uses
  it, because the test suite patches `ingest.resolve_device`, not this module's.
  Resolving the module-local name here would leave that patch dead and the
  tests would pass while observing nothing. This one is load-bearing.
* `chromadb` -- routed through the `ingest` module too, but only on principle:
  `ingest.chromadb` and this module's own `import chromadb` are the same module
  object, so patching `ingest.chromadb.PersistentClient` would already reach the
  code here. Belt-and-braces, not load-bearing.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Sequence

import numpy as np

from service.ranking import rank_results
from . import settings
from .harvest import UNKNOWN_DATE, _as_list, _first
from .journal import _write
from .paths import index_state_path
from .reporting import ProgressReporter, _format_duration, _utc_now

log = logging.getLogger("aisen.ingest")

INDEX_ID_SCHEME = "oai-sha256-v1"


def _ingest_module():
    """The `ingest` module, so patches on it keep reaching this module.

    `resolve_device` must be resolved here: the test suite patches
    `ingest.resolve_device`, and resolving the module-local name would leave that
    patch dead. Routing `chromadb` through here is belt-and-braces only --
    `ingest.chromadb` and the module-local `chromadb` are the same object, so
    patching `ingest.chromadb.PersistentClient` is visible either way. Do not
    "simplify" the `resolve_device` lookup away; the `chromadb` one is optional.

    The module-name lookup covers both entry points. The suite does
    `from ingestion import ingest`, which registers `ingestion.ingest`; the
    production entry point is `python -m ingestion.ingest`, which registers the
    module as `__main__` and never under its package name. Keying only on
    `__package__ + ".ingest"` therefore raised `KeyError` the moment the CLI
    touched Chroma.

    When both lookups miss -- the module registered under some other name -- this
    raises rather than returning `None`. Returning `None` turned the failure into
    an `AttributeError: 'NoneType' object has no attribute 'chromadb'` at the
    caller, several frames from the cause; the error here names the entry point.
    """
    module = sys.modules.get(__package__ + ".ingest") or sys.modules.get("__main__")
    if module is None:
        raise RuntimeError(
            "ingestion.index needs the `ingest` module in sys.modules; run the CLI "
            "as `python -m ingestion.ingest` or import `ingestion.ingest` first"
        )
    return module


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

    chromadb = _ingest_module().chromadb
    client = client or chromadb.PersistentClient(path=db_path)
    try:
        collection = client.get_collection(name=s.collection_name)
    except chromadb.errors.NotFoundError:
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
    """Build the exact text and Chroma metadata for one harvested record."""
    document = f"{item['title']}. {item['description']}"
    metadata = {
        "title": item["title"],
        "creators": ", ".join(_as_list(item.get("creators"))),
        "url": item.get("url", ""),
        "description": item["description"],
        "date": _first(item.get("date"), UNKNOWN_DATE),
        "oai_identifier": str(item.get("oai_identifier") or ""),
        "oai_datestamp": str(item.get("oai_datestamp") or ""),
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
    _write(path, json.dumps(payload, indent=2) + "\n")


def _resumable_stored_ids(
    client,
    *,
    fingerprint: str,
    state: dict | None,
    fresh: bool,
    model_name: str,
) -> set[str]:
    """The ids already in the collection, if this build may continue from them.

    Returns an empty set when the collection must be rebuilt from scratch, and
    in that case also deletes it, so the caller only has to add what it is
    told is missing. Resuming is legitimate only when a previous build of the
    *same* corpus with the *same* model was interrupted: any other state means
    the collection is a complete answer to a different question.
    """
    s = settings.get()
    chromadb = _ingest_module().chromadb
    if fresh or state is None or state.get("phase") != "building":
        try:
            client.delete_collection(name=s.collection_name)
        except chromadb.errors.NotFoundError:
            pass  # first build: there is nothing to replace
        return set()

    if state.get("fingerprint") != fingerprint or state.get("model") != model_name:
        log.info(
            "index restart",
            extra={"event": "index_resume_restarted", "extra_data": {
                "reason": "corpus or model changed since the partial build",
                "started_with": state.get("fingerprint"),
                "now": fingerprint,
            }},
        )
        try:
            client.delete_collection(name=s.collection_name)
        except chromadb.errors.NotFoundError:
            pass
        return set()

    collection = client.get_or_create_collection(
        name=s.collection_name,
        metadata={
            "hnsw:space": "cosine",
            "embedding_model": s.model_name,
            "id_scheme": INDEX_ID_SCHEME,
            "corpus_hash": fingerprint,
        },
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
    except _ingest_module().chromadb.errors.NotFoundError:
        return None


def _encode_in_chunks(
    model,
    documents: Sequence[str],
    chunk_size: int | None = None,
    cache_path: Path | None = None,
    *,
    progress_offset: int = 0,
    progress_total: int | None = None,
) -> list[list[float]]:
    """Embed `documents` in chunks, logging after each one.

    A single `model.encode(...)` over ~48k abstracts is tens of minutes with no
    output, which is indistinguishable from a hang. Encoding in chunks also
    bounds peak memory: the full matrix as Python floats is hundreds of MB.

    Encoding is the longest stage and the one worth resuming, so a build may
    pass `cache_path`: finished chunks are appended there (see `_append_vectors`)
    and a rerun skips straight past them. The cache is keyed by caller to one
    corpus and one model, and it is deleted once the rows are in the collection.
    """
    total = progress_total if progress_total is not None else len(documents) + progress_offset
    s = settings.get()
    # Bound each model call so a huge encode call cannot make the CLI appear hung.
    size = min(max(1, chunk_size or s.embed_chunk_size), 256)
    vectors: list[list[float]] = []
    progress = ProgressReporter(
        "embedding", total=total, start_done=progress_offset,
        message="embedding progress",
    )

    done = progress_offset

    def progress_snapshot() -> tuple[int, dict[str, object]]:
        return done, {"phase": "encode"}

    with progress.heartbeat(progress_snapshot):
        for start in range(0, len(documents), size):
            chunk = list(documents[start : start + size])
            encoded = model.encode(
                chunk,
                batch_size=s.embed_batch_size,
                show_progress_bar=False,
            ).tolist()
            vectors.extend(encoded)
            if cache_path is not None:
                _append_vectors(cache_path, encoded)
            done = progress_offset + len(vectors)
            progress.report(done, extra={"phase": "encode"})

    return vectors


def _append_vectors(cache_path: Path, rows: Sequence[Sequence[float]]) -> None:
    """Append embedded rows to the binary cache, readable by row count alone.

    `float32` is what the model produces anyway, and the row length is stored
    once so a resumed run can tell how many rows survived a kill: a partial
    tail is truncated to the last whole row rather than reused as a vector.
    """
    width = len(rows[0]) if rows else 0
    if not width:
        return
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    header = cache_path.parent / (cache_path.name + ".width")
    if not header.exists():
        header.write_text(str(width), encoding="utf-8")
    matrix = np.asarray(rows, dtype=np.float32)
    with cache_path.open("ab") as handle:
        handle.write(matrix.tobytes())
        handle.flush()
        os.fsync(handle.fileno())


def _cached_vectors(cache_path: Path, expected_rows: int) -> list[list[float]]:
    """Read the rows that reached the disk, dropping any partial tail row."""
    try:
        width = int((cache_path.parent / (cache_path.name + ".width")).read_text())
        raw = np.fromfile(cache_path, dtype=np.float32)
    except (OSError, ValueError):
        return []
    if not width or raw.size < width:
        return []
    rows = int(raw.size // width)
    if rows > expected_rows:
        rows = expected_rows
    return raw[: rows * width].reshape(rows, width).tolist()


def _clear_vectors(cache_path: Path) -> None:
    cache_path.unlink(missing_ok=True)
    (cache_path.parent / (cache_path.name + ".width")).unlink(missing_ok=True)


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
) -> int:
    """(Re)build the Chroma collection from the harvested JSON.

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
    """
    s = settings.get()
    json_path = json_path if json_path is not None else s.ingest_json_path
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
        raise ValueError(f"{json_path} is empty: run --harvest first")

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
    chromadb = _ingest_module().chromadb
    client = client or chromadb.PersistentClient(path=db_path)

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

    stored = _resumable_stored_ids(
        client,
        fingerprint=fingerprint,
        state=previous,
        fresh=fresh,
        model_name=model_name,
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

    # `device` is only known when this run loads the model, so it starts unset:
    # a caller that passes `model` in (the tests do) leaves it as None.
    device: str | None = None
    if model is None:
        from sentence_transformers import SentenceTransformer

        device = _ingest_module().resolve_device(s.embed_device)
        if stats is not None:
            stats["device"] = device
        log.info(
            "embedding device",
            extra={"event": "embedding_device_resolved", "extra_data": {
                "requested": s.embed_device,
                "device": device,
            }},
        )
        model = SentenceTransformer(model_name, device=device)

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
    }
    # Which device created this collection. Only known when this run loaded the
    # model, and only recorded on the build that creates the collection:
    # `get_or_create` leaves an existing collection's metadata alone.
    if device:
        collection_metadata["build_device"] = device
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


def upsert_index(
    json_path: str | Path | None = None,
    db_path: str | None = None,
    batch_size: int | None = None,
    model=None,
    client=None,
    embed_chunk_size: int | None = None,
    stats: dict | None = None,
) -> int:
    """Update only records whose text or searchable metadata has changed.

    This incremental indexing path requires a collection created with the
    stable-ID scheme; an older positional-ID collection must first go through
    one full `--index` rebuild.
    """
    s = settings.get()
    json_path = json_path if json_path is not None else s.ingest_json_path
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
    chromadb = _ingest_module().chromadb
    client = client or chromadb.PersistentClient(path=db_path)
    collection = _existing_collection(client)
    if collection is None:
        raise ValueError(
            "Chroma collection does not exist; run --index to build the "
            "stable-ID collection before using --upsert or --sync."
        )
    collection_metadata = collection.metadata or {}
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

    prepared: list[tuple[str, str, dict]] = []
    seen: set[str] = set()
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
            prepared.append((record_id, document, metadata))
            prepare_done = position
            prepare_progress.report(position, extra={"phase": "prepare"})

    corpus_fingerprint = _corpus_fingerprint([
        f"{record_id}:{metadata['record_hash']}"
        for record_id, _, metadata in prepared
    ], stage="upsert")
    if stats is not None:
        stats["corpus_hash"] = corpus_fingerprint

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
            from sentence_transformers import SentenceTransformer

            device = _ingest_module().resolve_device(s.embed_device)
            if stats is not None:
                stats["device"] = device
            log.info(
                "embedding device",
                extra={"event": "embedding_device_resolved", "extra_data": {
                    "requested": s.embed_device,
                    "device": device,
                }},
            )
            model = SentenceTransformer(model_name, device=device)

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

    # Keep the full-index fast path accurate after an incremental update.
    # This is written only after every metadata/vector operation has succeeded.
    collection.modify(metadata={
        **collection_metadata,
        "corpus_hash": corpus_fingerprint,
    })

    if stats is not None:
        stats.update({
            "updated": len(changed) + len(metadata_only),
            "reembedded": len(changed),
            "metadata_updated": len(metadata_only),
            "unchanged": unchanged,
            "added": added,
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
            "documents": collection.count(),
        }},
    )
    return len(changed) + len(metadata_only)


def query_demo(
    query: str,
    db_path: str | None = None,
    min_similarity: float | None = None,
    n_results: int | None = None,
    model=None,
    collection=None,
) -> list[dict]:
    """Sanity-check the index with the same ranking code as POST /search."""
    s = settings.get()
    db_path = db_path if db_path is not None else s.db_path
    min_similarity = min_similarity if min_similarity is not None else s.threshold_default
    n_results = n_results if n_results is not None else s.n_results
    if model is None:
        from sentence_transformers import SentenceTransformer

        device = _ingest_module().resolve_device(s.embed_device)
        log.info(
            "embedding device",
            extra={"event": "embedding_device_resolved", "extra_data": {
                "requested": s.embed_device,
                "device": device,
            }},
        )
        model = SentenceTransformer(s.model_name, device=device)

    if collection is None:
        chromadb = _ingest_module().chromadb
        client = chromadb.PersistentClient(path=db_path)
        collection = client.get_collection(s.collection_name)

    raw = collection.query(
        query_embeddings=[model.encode(query).tolist()],
        n_results=n_results,
        include=["metadatas", "distances"],
    )
    metadatas = raw["metadatas"][0] if raw["metadatas"] else []
    distances = raw["distances"][0] if raw["distances"] else []
    return [
        result.model_dump()
        for result in rank_results(metadatas, distances, min_similarity)
    ]
