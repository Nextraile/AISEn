"""Timestamps, durations, and the per-run history entry."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from . import settings


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _format_duration(seconds: float) -> str:
    total = int(max(0.0, seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def _write_run_summary(
    *,
    status: str,
    stage: str,
    started_at: str,
    duration_s: float,
    counts: dict[str, object],
    error: str | None = None,
    resume_from: dict | None = None,
) -> None:
    """Record how the last run ended, next to the data it produced.

    A removed `--rm` container takes its logs with it; this file is what answers
    "did the last ingest work?" from the host or from `/ready`.

    `data/history.json` is append-only JSONL: one line per *successful* run, so
    a resumed harvest leaves a record of every run that moved the corpus
    forward instead of overwriting the previous one. Failures are logged and
    reported by the CLI but not appended — a failed run produced no data, and
    a half-written line must never be readable as a successful one.

    `/ready` reads the last line, so nothing else needs to change to keep its
    contract: same keys, same shape, one entry.
    """
    s = settings.get()
    path = Path(s.ingest_json_path).parent / "history.json"
    payload = {
        "status": status,
        "stage": stage,
        "started_at": started_at,
        "finished_at": _utc_now(),
        "duration_s": round(duration_s, 1),
        "records_harvested": counts.get("records"),
        "records_skipped": counts.get("skipped"),
        "documents_indexed": counts.get("documents"),
        # Rows inserted into the collection by this run. `documents_indexed` is
        # the collection size, which after an incremental run was mostly already
        # there; this is what the run actually added. `None` only for the stages
        # that insert no rows at all (harvest, query).
        "documents_added": counts.get("added"),
        "target": s.ingest_target,
        "model": s.model_name,
        # Which device actually encoded this run. `None` when the build was a
        # no-op: no model was loaded, so there is no device to name.
        "device": counts.get("device"),
        "collection": s.collection_name,
        "error": error,
        # None on a run that started from scratch; otherwise what this run
        # inherited, so a short run in the history is explainable.
        "resume_from": resume_from,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    # Journal-first, fsync per entry: an interrupted append leaves at worst a
    # torn final line, and `service/app.py`'s `_last_ingest` skips an unparseable one.
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
