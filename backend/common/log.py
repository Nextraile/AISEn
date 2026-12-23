"""Structured logging shared by the API and ingestion pipeline.

Provides local timestamps with an explicit UTC offset, registered event names,
and matching text and JSON formatters for structured log records.
"""
from __future__ import annotations
import json
import logging
from contextvars import ContextVar, Token
import uuid
import warnings
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from common.config import SETTINGS


# Closed application event vocabulary. Keep messages free to change independently.
EVENT_NAMES = frozenset({
    "external_log",
    "ingest_started",
    "stage_started",
    "stage_completed",
    "ingest_refused",
    "oai_sync_blocked",
    "ingest_failed",
    "ingest_completed",
    "ingest_previous_run_incomplete",
    "ingest_previous_run_failed",
    "resume",
    "ingest_progress",
    "harvest_journal_replacement_completed",
    "harvest_journal_rebuild_completed",
    "harvest_journal_discarded_unreadable",
    "harvest_journal_discarded_reset",
    "harvest_resume_accounting_reconciled",
    "harvest_completed",
    "harvest_end_of_list",
    "harvest_page_repaired",
    "harvest_page_retry",
    "harvest_artifact_discarded",
    "seed_extras_dropped",
    "seed_watermark_unavailable",
    "harvest_record_metadata_parse_failed",
    "harvest_record_conversion_failed",
    "index_resume_restarted",
    "index_up_to_date",
    "embedding_started",
    "embedding_device_resolved",
    "index_completed",
    "index_upsert_completed",
    "index_mass_delete_refused",
    "index_backup_completed",
    "ingest_failure_marker_write_failed",
    "journal_read_completed",
    "harvested_read_completed",
    "oai_sync_granularity_changed",
    "oai_sync_baseline_anchored",
    "oai_sync_baseline_datestamps_unavailable",
    "oai_sync_window_restarted",
    "oai_sync_deleted_record_headers_unavailable",
    "oai_sync_record_skipped",
    "oai_sync_no_records_match",
    "oai_sync_completed",
    "oai_sync_hidden_edits",
    "normalize_completed",
    "normalize_limited",
    "normalize_nonconvergent",
    "normalize_keyword_audit",
    "filter_completed",
    "ingest_lock_unavailable",
    "logging_file_unavailable",
    "service_configuration",
    "service_database_opening",
    "service_database_ready",
    "service_collection_empty",
    "service_collection_metric_mismatch",
    "service_collection_model_mismatch",
    "service_collection_dtype_mismatch",
    "service_collection_window_mismatch",
    "service_collection_unavailable",
    "service_oai_sync_failure_marker_unreadable",
    "service_model_loading",
    "service_model_ready",
    "service_llm_summaries_disabled",
    "service_llm_summaries_enabled",
    "service_request_failed",
    "service_rate_limited",
    "service_request_completed",
    "service_unhandled_error",
    "service_citations_dropped",
    "service_llm_timeout",
    "service_llm_failed",
    "service_llm_unexpected_failure",
    "service_search_completed",
    "service_missing_identity",
})

# A run ID is scoped to one ingestion execution and copied into every log record.
_RUN_ID: ContextVar[str | None] = ContextVar("aisen_run_id", default=None)


def new_run_id() -> str:
    """Return a globally unique identifier for one ingestion execution."""
    return uuid.uuid4().hex


def set_run_id(run_id: str) -> Token[str | None]:
    """Set the active ingestion run ID in the current execution context."""
    return _RUN_ID.set(run_id)


def reset_run_id(token: Token[str | None]) -> None:
    """Restore the context that was active before an ingestion run."""
    _RUN_ID.reset(token)


class RunIdFilter(logging.Filter):
    """Attach the active ingestion run ID to every record handled in its context."""
    def filter(self, record: logging.LogRecord) -> bool:
        run_id = _RUN_ID.get()
        if run_id is not None:
            record.run_id = run_id
        return True


_OWNED = "_aisen_handler"

def _service_name(name: str) -> str:
    parts = name.split(".")
    return parts[1] if parts[0] == "aisen" and len(parts) > 1 else parts[0]

def _event_name(record: logging.LogRecord) -> str:
    explicit = getattr(record, "event", None)
    if not explicit:
        return "external_log"
    event = str(explicit)
    if event not in EVENT_NAMES:
        # Formatters must never discard an otherwise useful log record because
        # of a typo. Preserve the bad token as data so it remains diagnosable.
        record.invalid_event = event
        warnings.warn(
            f"Unknown logging event token {event!r}; using external_log",
            RuntimeWarning,
            stacklevel=2,
        )
        return "external_log"
    return event

def _timestamp(record: logging.LogRecord) -> str:
    """Render the record's epoch in the machine's zone, keeping its offset.

    `record.created` is zone-independent, so the same instant becomes WIB when
    `TZ=Asia/Jakarta` and UTC on a UTC host. The explicit `+07:00` suffix lets a
    reader in another zone convert without guessing which clock was used.
    """
    return datetime.fromtimestamp(record.created).astimezone().isoformat(timespec="milliseconds")

def _text_timestamp(record: logging.LogRecord) -> str:
    """Human-facing variant of `_timestamp`: `YYYY-MM-DD HH:MM:SS.mmm +07:00`.

    The ISO `T` and the packed offset read as one dense token; a space and a
    detached offset keep the same instant while scanning faster. JSON keeps the
    strict ISO form so collectors never see two shapes.
    """
    stamp = datetime.fromtimestamp(record.created).astimezone()
    offset = stamp.strftime("%z")
    return f"{stamp:%Y-%m-%d %H:%M:%S}.{stamp.microsecond // 1000:03d} {offset[:3]}:{offset[3:]}"

def _record_data(record: logging.LogRecord) -> dict[str, Any]:
    data = dict(getattr(record, "extra_data", None) or {})
    invalid_event = getattr(record, "invalid_event", None)
    if invalid_event is not None:
        data.setdefault("invalid_event", invalid_event)
    for name in ("request_id", "method", "path", "status", "duration_ms", "documents",
                 "stage", "progress", "run_id", "rate_per_s", "eta_s", "percent", "done", "total"):
        value = getattr(record, name, None)
        if value is not None and name not in data:
            data[name] = value
    return data

def _flatten(value: Any, prefix: str = "") -> list[tuple[str, Any]]:
    if isinstance(value, dict):
        pairs = []
        for key, child in value.items():
            name = f"{prefix}.{key}" if prefix else str(key)
            pairs.extend(_flatten(child, name))
        return pairs
    return [(prefix, value)]

def _json_default(value: Any) -> Any:
    """Serialize filesystem paths while keeping unknown types explicit."""
    if isinstance(value, os.PathLike):
        return os.fspath(value)
    raise TypeError(
        f"Object of type {type(value).__name__} is not JSON serializable"
    )


def _text_value(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=_json_default)

class TextFormatter(logging.Formatter):
    """Compact terminal frame with structured data matching JsonFormatter."""
    def format(self, record: logging.LogRecord) -> str:
        head = f"[{_text_timestamp(record)}] [{record.levelname}] [{_service_name(record.name)}]: "
        phrase = record.getMessage().replace("\n", " ")
        pairs = [("event", _event_name(record))]
        pairs.extend(_flatten(_record_data(record)))
        if pairs:
            phrase += " | " + ", ".join(f"{k}={_text_value(v)}" for k, v in pairs)
        line = head + phrase
        if record.exc_info:
            traceback = self.formatException(record.exc_info)
            run_id = getattr(record, "run_id", None)
            if run_id is not None:
                # Text logs are commonly extracted with grep. Tag every
                # continuation line so the full traceback stays with its run.
                traceback = "\n".join(
                    f'run_id="{run_id}" | {part}'
                    for part in traceback.splitlines()
                )
            line += "\n" + traceback
        return line

class JsonFormatter(logging.Formatter):
    """One JSON object per line; call-site fields are isolated under data."""
    def format(self, record: logging.LogRecord) -> str:
        payload = {"timestamp": _timestamp(record), "severity": record.levelname,
                   "logger": record.name, "event": _event_name(record),
                   "data": _record_data(record)}
        if record.exc_info:
            payload["data"]["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=_json_default)

def _build_formatter() -> logging.Formatter:
    return JsonFormatter() if SETTINGS.log_format == "json" else TextFormatter()

def configure_logging(service: str) -> logging.Logger:
    """Configure application logging once, then return service's logger."""
    root = logging.getLogger()
    if not any(getattr(h, "_aisen_handler", False) for h in root.handlers):
        formatter = _build_formatter()
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(formatter)
        setattr(stream, "_aisen_handler", True)
        stream.addFilter(RunIdFilter())
        root.addHandler(stream)
        if SETTINGS.log_file:
            path = Path(SETTINGS.log_file)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                handler = logging.FileHandler(path, encoding="utf-8")
            except OSError as error:
                logging.getLogger(service).warning(
                    "log file unavailable",
                    extra={
                        "event": "logging_file_unavailable",
                        "extra_data": {
                            "path": path,
                            "error": "{}: {}".format(type(error).__name__, error),
                        },
                    },
                )
            else:
                handler.setFormatter(formatter)
                setattr(handler, "_aisen_handler", True)
                handler.addFilter(RunIdFilter())
                root.addHandler(handler)
    root.setLevel(SETTINGS.log_level)
    return logging.getLogger(service)
