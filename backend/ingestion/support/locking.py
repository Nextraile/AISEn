"""Single-writer lock for an ingest run."""

from __future__ import annotations

import errno
import logging
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import settings
from ..reporting import _utc_now

log = logging.getLogger("aisen.ingest")


class IngestLocked(RuntimeError):
    """Another ingest already holds the single-writer lock."""


@contextmanager
def ingest_lock(path: Path | None = None) -> Iterator[None]:
    """Refuse to run two ingests against the same directory.

    The collection is rewritten in place (delete, then re-add), so two processes
    running at once interleave a delete with the other's inserts and the winne
    is undefined. That is worth a hard stop, not a warning.
    """
    lock_path = path or Path(settings.get().temp_dir) / ".ingest.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+", encoding="utf-8")

    try:
        import fcntl  # POSIX only; Docker and WSL both have it
    except ImportError:
        log.debug("fcntl unavailable on this platform; skipping the ingest lock", extra={"event": "ingest_lock_unavailable"})
        yield
        handle.close()
        return

    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno not in {errno.EAGAIN, errno.EWOULDBLOCK}:
            handle.close()
            raise
        try:
            holder = lock_path.read_text(encoding="utf-8").strip()
        except OSError:
            holder = ""
        handle.close()
        raise IngestLocked(
            "another ingest is already running"
            + (f" ({holder})" if holder else "")
            + "; wait for it to finish"
        ) from None

    handle.seek(0)
    handle.truncate()
    handle.write(f"pid {os.getpid()} started {_utc_now()}")
    handle.flush()
    try:
        yield
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()
