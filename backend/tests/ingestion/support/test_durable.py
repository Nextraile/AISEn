"""`ingestion.support.durable`: atomic writes that survive a crash."""

from ingestion.support import durable


def test_atomic_write_fsyncs_the_directory(tmp_path, monkeypatch):
    seen = []
    original = durable._fsync_directory

    def record(directory):
        seen.append(directory)
        return original(directory)

    monkeypatch.setattr(durable, "_fsync_directory", record)
    sub = tmp_path / "sub"
    sub.mkdir()

    durable._atomic_write(sub / "file.txt", "x")

    assert seen == [sub]
    assert (sub / "file.txt").read_text(encoding="utf-8") == "x"
    assert durable._fsync_directory(tmp_path / "does-not-exist") is None
