"""The database backup, its verification, and the free-space gate."""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

from ..reporting import _utc_now

log = logging.getLogger("aisen.ingest")

# Free space a full build needs beyond the backup copy: the in-progress Chroma
# build, which is roughly the size of the collection being rebuilt.
BUILD_HEADROOM_FACTOR = 1.0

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
