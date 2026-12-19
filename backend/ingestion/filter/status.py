"""Per-stage counts and hashes for `--status`, without running a stage."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ..support.paths import pipeline_paths
from .verify import (
    _count_json_array,
    _read_verdict_header,
)
from .version import filter_version


def filter_status(*, temp_dir: str | Path | None = None) -> dict:
    """Per-stage counts and hashes for `--status`, without running a stage."""
    out_paths = pipeline_paths(temp_dir)
    status: dict[str, object] = {"filter_version": filter_version()}

    def digest(path: Path) -> str | None:
        try:
            return hashlib.sha256(path.read_bytes()).hexdigest()
        except FileNotFoundError:
            return None

    try:
        manifest = json.loads(
            out_paths.normalize_manifest.read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        manifest = {}
    status["normalize"] = {
        "present": out_paths.normalized.exists(),
        "record_count": manifest.get("record_count"),
        "input_sha256": manifest.get("input_sha256"),
        "filter_version": manifest.get("filter_version"),
        "sha256": digest(out_paths.normalized),
    }
    filtered = out_paths.filtered
    refined = out_paths.refined
    if filtered.exists():
        filtered_lines, filtered_version = _read_verdict_header(filtered)
    else:
        filtered_lines, filtered_version = 0, None
    if refined.exists():
        try:
            refined_records, refined_version = _count_json_array(refined)
        except ValueError:
            refined_records, refined_version = 0, None
    else:
        refined_records, refined_version = 0, None
    status["filter"] = {
        "present": filtered.exists() and refined.exists(),
        "scanned": filtered_lines,
        "kept": refined_records,
        "dropped_total": filtered_lines - refined_records,
        "filtered_version": filtered_version,
        "refined_version": refined_version,
        "filtered_sha256": digest(filtered),
        "refined_sha256": digest(refined),
    }
    # Stage 4's input is `refined.json` and its output is the collection, so
    # `--status` reports the same count stage 4 will index, plus the version
    # an `--upsert` will be gated against.
    status["index"] = {
        "present": refined.exists(),
        "records": refined_records,
        "filter_version": refined_version,
        "source": str(refined),
    }
    return status
