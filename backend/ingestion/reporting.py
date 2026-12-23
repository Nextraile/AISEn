"""Timestamps, durations, and the per-run history entry."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextvars import copy_context
from contextlib import contextmanager
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Lock, Thread

from .support import settings
from .support.paths import history_path, run_marker_path


class ProgressReporter:
    """Emit wall-clock progress lines with the shared ingestion vocabulary."""

    def __init__(
        self,
        stage: str,
        total: int | None = None,
        *,
        interval_s: float | None = None,
        start_done: int = 0,
        message: str | None = None,
    ) -> None:
        self.stage = stage
        self.total = total
        self.start_done = int(start_done)
        configured = settings.get().progress_interval_seconds if interval_s is None else interval_s
        self.interval_s = max(0.1, float(configured))
        self.started = time.monotonic()
        self.last_logged = self.started
        self.message = message or f"{stage} progress"
        self.logger = logging.getLogger("aisen.ingest")
        self._lock = Lock()

    def report(
        self,
        done: int,
        *,
        extra: dict[str, object] | None = None,
        force: bool = False,
    ) -> bool:
        """Log after the configured wall-clock interval; return whether emitted."""
        # The regular loop and background heartbeat may arrive together.
        # Keep the cadence check and timestamp update atomic.
        with self._lock:
            now = time.monotonic()
            if not force and now - self.last_logged < self.interval_s:
                return False
            elapsed_s = max(now - self.started, 1e-9)
            processed = max(0, int(done) - self.start_done)
            rate = processed / elapsed_s
            percent = (
                100.0 * int(done) / self.total
                if self.total is not None and self.total > 0
                else None
            )
            eta = (
                max(0, self.total - int(done)) / rate
                if self.total is not None and rate > 0
                else None
            )
            data: dict[str, object] = {
                "stage": self.stage,
                "done": int(done),
                "total": self.total,
                "percent": percent,
                "rate_per_s": rate,
                "eta_s": eta,
            }
            if extra:
                data.update(extra)
            self.logger.info(
                self.message,
                extra={"event": "ingest_progress", "extra_data": data},
            )
            self.last_logged = now
            return True

    @contextmanager
    def heartbeat(
        self,
        snapshot: Callable[[], tuple[int, dict[str, object]]],
        wait: Callable[[float], bool] | None = None,
    ) -> Iterator[None]:
        """Keep emitting progress while one blocking operation is in flight."""
        stop = Event()

        def pulse() -> None:
            pause = stop.wait if wait is None else wait
            while not pause(self.interval_s):
                try:
                    done, extra = snapshot()
                    self.report(done, extra=extra)
                except Exception:
                    self.logger.exception(
                        "progress heartbeat snapshot failed",
                        extra={"extra_data": {"stage": self.stage}},
                    )
                    return

        context = copy_context()
        thread = Thread(
            target=context.run,
            args=(pulse,),
            name=f"aisen-progress-{self.stage}",
            daemon=True,
        )
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()

    def iterate(
        self,
        items: Iterable[object],
        snapshot: Callable[[], tuple[int, dict[str, object]]],
    ) -> Iterator[object]:
        """Iterate while a heartbeat remains active, including during blocked next calls."""
        with self.heartbeat(snapshot):
            yield from items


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



def _run_marker_path() -> Path:
    return run_marker_path()


def _write_run_marker(payload: dict) -> None:
    """Durably record the active run so a later process can detect hard kills."""
    path = _run_marker_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def begin_run(*, started_at: str, stage: str, run_id: str | None = None) -> None:
    """Warn about an earlier run that never reached its completion marker."""
    path = _run_marker_path()
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    if isinstance(previous, dict):
        previous_status = str(previous.get("status", "running"))
        incomplete = previous_status == "running"
        log = logging.getLogger("aisen.ingest")
        log.warning(
            (
                "previous ingestion run did not complete"
                if incomplete
                else "previous ingestion run ended unsuccessfully"
            ),
            extra={"event": (
                "ingest_previous_run_incomplete"
                if incomplete
                else "ingest_previous_run_failed"
            ), "extra_data": {
                "previous_run_id": previous.get("run_id"),
                "previous_started_at": previous.get("started_at"),
                "previous_stage": previous.get("stage", "unknown"),
                "previous_status": previous_status,
                "previous_error": previous.get("error"),
            }},
        )
    _write_run_marker({
        "status": "running", "run_id": run_id,
        "started_at": started_at, "stage": stage,
    })


def set_run_stage(
    *, started_at: str, stage: str, run_id: str | None = None
) -> None:
    _write_run_marker({
        "status": "running", "run_id": run_id,
        "started_at": started_at, "stage": stage,
    })


def mark_run_failed(
    *, started_at: str, stage: str, error: str, run_id: str | None = None
) -> None:
    _write_run_marker({
        "status": "failed", "run_id": run_id,
        "started_at": started_at, "stage": stage, "error": error,
    })


@contextmanager
def preserve_failed_run_marker(
    *, started_at: str, stage: Callable[[], str], run_id: str | None = None
) -> Iterator[None]:
    """Persist a caught failure before the caller releases the ingestion lock."""
    try:
        yield
    except Exception as error:
        try:
            mark_run_failed(
                started_at=started_at,
                stage=stage(),
                error="{}: {}".format(type(error).__name__, error),
                run_id=run_id,
            )
        except OSError as marker_error:
            logging.getLogger("aisen.ingest").error(
                "INGEST RUN MARKER WRITE FAILED",
                extra={
                    "event": "ingest_failure_marker_write_failed",
                    "extra_data": {"error": str(marker_error)},
                },
            )
        raise


def finish_run() -> None:
    _run_marker_path().unlink(missing_ok=True)


def _last_corpus_hash(path: Path) -> str | None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and value.get("corpus_hash"):
            return str(value["corpus_hash"])
    return None

def _write_run_summary(
    *,
    status: str,
    stage: str,
    started_at: str,
    duration_s: float,
    counts: dict[str, object],
    error: str | None = None,
    resume_from: dict | None = None,
    run_id: str | None = None,
) -> None:
    """Record how the last run ended, next to the data it produced.

    A removed `--rm` container takes its logs with it; this file is what answers
    "did the last ingest work?" from the host or from `/ready`.

    `TEMP_DIR/history.json` is append-only JSONL: one line per *successful* run, so
    a resumed harvest leaves a record of every run that moved the corpus
    forward instead of overwriting the previous one. Failures are logged and
    reported by the CLI but not appended — a failed run produced no data, and
    a half-written line must never be readable as a successful one.

    `/ready` reads the last line, so nothing else needs to change to keep its
    contract: same keys, same shape, one entry.
    """
    s = settings.get()
    path = history_path()
    previous_corpus_hash = _last_corpus_hash(path)
    corpus_hash = counts.get("corpus_hash")
    payload = {
        "run_id": run_id,
        "status": status,
        "corpus_hash": corpus_hash,
        "previous_corpus_hash": previous_corpus_hash,
        "corpus_changed": (
            None if corpus_hash is None or previous_corpus_hash is None
            else corpus_hash != previous_corpus_hash
        ),
        "stage": stage,
        "started_at": started_at,
        "finished_at": _utc_now(),
        "run_duration_s": round(duration_s, 1),
        "stage_durations_s": counts.get("stage_durations_s", {}),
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
        # The dtype and window the run actually embedded with. `None` for the
        # same reason `device` is: a no-op build loads no model.
        "embed_dtype": counts.get("embed_dtype"),
        "embed_max_seq_length": s.embed_max_seq_length,
        "model_window": counts.get("model_window"),
        "collection": s.collection_name,
        "error": error,
        # None on a run that started from scratch; otherwise what this run
        # inherited, so a short run in the history is explainable.
        "resume_from": resume_from,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    # Journal-first, fsync per entry: an interrupted append leaves at worst a
    # torn final line, and `service/main.py`'s `_last_ingest` skips an unparseable one.
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
