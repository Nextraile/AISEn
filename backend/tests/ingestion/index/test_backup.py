"""Tests for `ingestion.index.backup`: the pre-build copy and its checks."""

import pytest

from ingestion.index import backup as backup_module


def test_backup_copies_and_verifies_the_database(tmp_path):
    db = tmp_path / "vector_db"
    db.mkdir()
    (db / "chroma.sqlite3").write_bytes(b"x" * 128)
    (db / "segment").mkdir()
    (db / "segment" / "data.bin").write_bytes(b"y" * 64)

    target = backup_module._backup_before_build(db)

    assert target is not None
    assert target.parent.name == "backups"
    assert (target / "chroma.sqlite3").read_bytes() == b"x" * 128
    assert (target / "segment" / "data.bin").read_bytes() == b"y" * 64
    # The original is untouched: a copy, not a move.
    assert db.is_dir()


def test_backup_refuses_when_free_space_is_short(tmp_path, monkeypatch):
    db = tmp_path / "vector_db"
    db.mkdir()
    (db / "chroma.sqlite3").write_bytes(b"x" * 1024)

    monkeypatch.setattr(
        backup_module.shutil, "disk_usage",
        lambda path: type("U", (), {"free": 0, "total": 1, "used": 1})(),
    )
    with pytest.raises(ValueError, match="free disk space"):
        backup_module._backup_before_build(db)
    assert not (tmp_path / "backups").exists()


def test_backup_verification_catches_a_short_copy(tmp_path):
    source = tmp_path / "a"
    backup_dir = tmp_path / "b"
    source.mkdir()
    backup_dir.mkdir()
    (source / "one").write_bytes(b"1" * 10)
    (backup_dir / "one").write_bytes(b"1" * 5)

    with pytest.raises(ValueError, match="failed verification"):
        backup_module._verify_backup(source, backup_dir)
