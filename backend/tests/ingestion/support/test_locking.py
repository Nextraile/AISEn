"""`ingestion.support.locking`: `ingest_lock` makes `main` single-writer."""

import errno

import pytest

from ingestion.support import locking


def test_ingest_lock_refuses_a_second_writer(tmp_path):
    pytest.importorskip("fcntl")
    lock = tmp_path / ".ingest.lock"

    with locking.ingest_lock(lock):
        with pytest.raises(locking.IngestLocked, match="already running"):
            with locking.ingest_lock(lock):
                pass

    # Released: a later run can take the lock again.
    with locking.ingest_lock(lock):
        pass


def test_ingest_lock_reraises_a_real_io_error(tmp_path, monkeypatch):
    fcntl = pytest.importorskip("fcntl")
    lock = tmp_path / ".ingest.lock"

    def deny(handle, operation):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(fcntl, "flock", deny)

    with pytest.raises(OSError) as caught:
        with locking.ingest_lock(lock):
            pass

    assert caught.value.errno == errno.EIO
    assert not isinstance(caught.value, locking.IngestLocked)
