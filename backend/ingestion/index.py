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
import shutil
import sys
import time
from pathlib import Path
from typing import Sequence

import numpy as np

from common.model_window import model_windows
from service.ranking import rank_results
from . import settings
from .harvest import UNKNOWN_DATE, _as_list, _first
from .journal import _write
from .paths import index_state_path, pipeline_paths
from .pipeline import filter_version
from .reporting import ProgressReporter, _format_duration, _utc_now

log = logging.getLogger("aisen.ingest")

INDEX_ID_SCHEME = "oai-sha256-v1"

# `--upsert` refuses to delete more than this share of the collection in one
# run unless `--allow-mass-delete` is passed.
MASS_DELETE_LIMIT = 0.10

# Free space a full build needs beyond the backup copy: the in-progress Chroma
# build, which is roughly the size of the collection being rebuilt.
BUILD_HEADROOM_FACTOR = 1.0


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


# ---- backup, verification, and the free-space gate -------------------------
def _directory_size(path: Path) -> int:
    """Bytes occupied by every file under `path` (0 when it does not exist)."""
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                continue
    return total


def _require_free_space(db_path: Path) -> int:
    """Refuse the build when the disk cannot hold the backup and the rebuild.

    A full build holds, at once: the four pipeline artifacts (`harvested.jsonl`,
    `normalized.jsonl`, `filtered.jsonl`, `refined.json`), the copy of the
    existing database, and the in-progress Chroma build. The last two are the
    ones this checks, since the artifacts are already on disk. The copy is the
    size of `db_path`; the in-progress build is budgeted at the same size.

    Measured on the shipped corpus: `data/vector_db` is 1.2 GB and
    `harvested.jsonl` 105 MB; the four artifacts together are roughly 800 MB,
    so a full rebuild needs on the order of 3 GB free. Returns the free bytes
    it saw, so the run can log them.
    """
    needed = 0
    if db_path.exists():
        needed = int(_directory_size(db_path) * (1 + BUILD_HEADROOM_FACTOR))
    free = shutil.disk_usage(db_path if db_path.exists() else db_path.parent).free
    if free < needed:
        raise ValueError(
            f"not enough free disk space to rebuild {db_path}: "
            f"{needed} bytes needed (backup copy plus in-progress build), "
            f"{free} bytes free. Free space, or build into a directory on "
            "another filesystem with --db, before running --index."
        )
    return free


def _backup_before_build(db_path: str | Path) -> Path | None:
    """Copy the database to `data/backups/<utc>/` and verify the copy.

    The vector DB is the one artifact with no rollback: the JSON files
    regenerate in seconds, the collection takes a full encode. So before a
    full build touches it, the existing directory is copied and the copy is
    verified by walking both trees and comparing every file's relative path and
    size, plus the total byte count. Any mismatch deletes the copy and refuses
    the build: a backup that cannot be trusted is worse than a clear refusal.

    Returns the backup directory, or `None` when there was nothing to copy (a
    first build). The swap itself is deliberately not automated -- see the
    operator procedure in `docs/DATA.md`.
    """
    db = Path(db_path)
    if not db.is_dir() or not any(db.iterdir()):
        return None
    free = _require_free_space(db)
    stamp = _utc_now().replace(":", "").replace("-", "")
    target = db.parent / "backups" / stamp
    suffix = 0
    while target.exists():
        suffix += 1
        target = db.parent / "backups" / f"{stamp}-{suffix}"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(db, target)
    try:
        _verify_backup(db, target)
    except ValueError:
        shutil.rmtree(target, ignore_errors=True)
        raise
    log.info(
        "vector database backed up",
        extra={"event": "index_backup_completed", "extra_data": {
            "source": str(db),
            "backup": str(target),
            "bytes": _directory_size(target),
            "free_bytes": free,
        }},
    )
    return target


def _verify_backup(source: Path, backup: Path) -> None:
    """Compare every relative path and size, and the totals. Raise on any gap."""

    def inventory(root: Path) -> dict[str, int]:
        seen: dict[str, int] = {}
        for current, _dirs, files in os.walk(root):
            for name in files:
                path = Path(current) / name
                seen[str(path.relative_to(root))] = path.stat().st_size
        return seen

    original = inventory(source)
    copied = inventory(backup)
    missing = sorted(set(original) - set(copied))
    extra = sorted(set(copied) - set(original))
    differing = sorted(
        name for name in set(original) & set(copied)
        if original[name] != copied[name]
    )
    if missing or extra or differing or sum(original.values()) != sum(copied.values()):
        raise ValueError(
            f"backup of {source} into {backup} failed verification: "
            f"{len(missing)} files missing, {len(extra)} unexpected, "
            f"{len(differing)} with a different size, "
            f"{sum(original.values())} bytes expected, "
            f"{sum(copied.values())} copied. The build was refused and the "
            "partial backup removed."
        )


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
        _write(header, str(width))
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
        model = SentenceTransformer(model_name, device=device)
        # Both window numbers are only knowable once the model is loaded, which
        # is why this line sits below construction rather than above it.
        effective, ceiling = model_windows(model)
        log.info(
            "embedding device",
            extra={"event": "embedding_device_resolved", "extra_data": {
                "requested": s.embed_device,
                "device": device,
                "max_seq_length": effective,
                "max_position_embeddings": ceiling,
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
            from sentence_transformers import SentenceTransformer

            device = _ingest_module().resolve_device(s.embed_device)
            if stats is not None:
                stats["device"] = device
            model = SentenceTransformer(model_name, device=device)
            effective, ceiling = model_windows(model)
            log.info(
                "embedding device",
                extra={"event": "embedding_device_resolved", "extra_data": {
                    "requested": s.embed_device,
                    "device": device,
                    "max_seq_length": effective,
                    "max_position_embeddings": ceiling,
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


def query_demo(
    query: str,
    db_path: str | None = None,
    min_similarity: float | None = None,
    n_results: int | None = None,
    model=None,
    collection=None,
) -> list[dict]:
    """Sanity-check the index with the same ranking code as GET /api/v1/journals."""
    s = settings.get()
    db_path = db_path if db_path is not None else s.db_path
    min_similarity = min_similarity if min_similarity is not None else s.threshold_default
    n_results = n_results if n_results is not None else s.n_results
    if model is None:
        from sentence_transformers import SentenceTransformer

        device = _ingest_module().resolve_device(s.embed_device)
        model = SentenceTransformer(s.model_name, device=device)
        effective, ceiling = model_windows(model)
        log.info(
            "embedding device",
            extra={"event": "embedding_device_resolved", "extra_data": {
                "requested": s.embed_device,
                "device": device,
                "max_seq_length": effective,
                "max_position_embeddings": ceiling,
            }},
        )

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
