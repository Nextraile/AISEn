"""Chunked embedding and the on-disk vector cache."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Sequence

import numpy as np

from ..reporting import ProgressReporter
from ..support import durable, settings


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
        durable._atomic_write(header, str(width))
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
