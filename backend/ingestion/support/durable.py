"""Durable writes shared by the ingestion stages.

`_atomic_write` lives here rather than beside one of its consumers because the
harvest stage, the incremental sync stage and the filter stage all need it, and
naming the module after either would force the other to import across a
responsibility boundary.
"""

from __future__ import annotations

import os
from pathlib import Path


def _fsync_directory(directory: Path) -> None:
    """Make a rename durable. Best effort: POSIX only, silent where unsupported."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write(path: Path, text: str) -> None:
    """Replace `path` in one step, so a crash never leaves it half-written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    _fsync_directory(path.parent)
