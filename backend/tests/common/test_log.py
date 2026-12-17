"""Tests for shared logging utilities and text/JSON formatters."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import PurePosixPath, PureWindowsPath

import pytest

from common.log import (
    JsonFormatter, RunIdFilter, TextFormatter, new_run_id, reset_run_id, set_run_id,
)


def make_record(
    message: str = "Harvest progress",
    *,
    name: str = "aisen.ingest",
    level: int = logging.INFO,
    data: dict | None = None,
    **extra,
) -> logging.LogRecord:
    record = logging.LogRecord(
        name, level, __file__, 1, message, (), None, func="make_record"
    )
    record.created = 1_796_284_800.123
    if data is not None:
        record.extra_data = data
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_json_has_stable_envelope_and_local_millisecond_timestamp():
    payload = json.loads(JsonFormatter().format(make_record()))

    assert set(payload) == {"timestamp", "severity", "logger", "event", "data"}
    stamp = datetime.fromisoformat(payload["timestamp"])
    # Local wall-clock time, not a fixed zone: the instant round-trips and the
    # stamp names its offset instead of assuming `Z`.
    assert stamp.utcoffset() is not None
    assert stamp.timestamp() == pytest.approx(1_796_284_800.123, abs=0.001)
    assert stamp.microsecond == 123_000
    assert payload["severity"] == "INFO"
    assert payload["logger"] == "aisen.ingest"


def test_json_uses_explicit_event_name():
    payload = json.loads(JsonFormatter().format(make_record(event="ingest_progress")))
    assert payload["event"] == "ingest_progress"


def test_json_uses_stable_external_fallback_event_when_not_supplied():
    first = json.loads(JsonFormatter().format(make_record("Harvest: 50% complete!")))
    second = json.loads(JsonFormatter().format(make_record("Harvest finished")))
    assert first["event"] == "external_log"
    assert second["event"] == first["event"]


def test_json_keeps_call_site_data_nested_and_typed():
    payload = json.loads(
        JsonFormatter().format(
            make_record(
                data={
                    "stage": "harvest",
                    "done": 12,
                    "total": None,
                    "details": {"kept": 10},
                }
            )
        )
    )
    assert payload["data"] == {
        "stage": "harvest",
        "done": 12,
        "total": None,
        "details": {"kept": 10},
    }


def test_json_collects_standard_progress_fields():
    payload = json.loads(
        JsonFormatter().format(
            make_record(data={
                "stage": "embedding", "done": 25, "total": 100,
                "percent": 25.0, "eta_s": None,
            })
        )
    )
    assert payload["data"] == {
        "stage": "embedding",
        "done": 25,
        "total": 100,
        "percent": 25.0,
        "eta_s": None,
    }


def test_text_uses_same_frame_and_flattens_nested_data():
    line = TextFormatter().format(
        make_record(
            event="ingest_progress",
            data={
                "stage": "harvest",
                "done": 12,
                "dropped": {"deleted": 2, "duplicate": 1},
            }
        )
    )

    assert line.startswith("[2026-")
    wall, offset = line[1:line.index("]")].rsplit(" ", 1)
    stamp = datetime.fromisoformat(f"{wall}{offset}")
    assert stamp.utcoffset() is not None
    assert stamp.timestamp() == pytest.approx(1_796_284_800.123, abs=0.001)
    assert "] [INFO] [ingest]: Harvest progress | " in line
    assert 'event="ingest_progress"' in line
    assert 'stage="harvest"' in line
    assert "done=12" in line
    assert "dropped.deleted=2" in line
    assert "dropped.duplicate=1" in line
    assert "\n" not in line


def test_text_formatter_collapses_actual_message_newlines():
    line = TextFormatter().format(make_record("first line\nsecond line"))

    assert "first line second line" in line
    assert "\n" not in line


def test_text_formatter_separates_traceback_with_an_actual_newline():
    import sys

    try:
        raise ValueError("broken record")
    except ValueError:
        record = make_record("Ingestion failed")
        record.exc_info = sys.exc_info()

    record.run_id = "traceback-run-123"
    line = TextFormatter().format(record)

    assert "\nrun_id=\"traceback-run-123\" | Traceback (most recent call last):" in line
    traceback_lines = line.splitlines()[1:]
    assert traceback_lines
    assert all('run_id="traceback-run-123" | ' in part for part in traceback_lines)

def test_text_encodes_values_without_losing_types():
    line = TextFormatter().format(
        make_record(data={"message": "a | b", "count": 4, "active": True})
    )
    assert 'message="a | b"' in line
    assert "count=4" in line
    assert "active=true" in line


def test_json_serializes_exception_under_data():
    try:
        raise ValueError("broken record")
    except ValueError:
        import sys

        record = make_record("Ingestion failed")
        record.exc_info = sys.exc_info()

    payload = json.loads(JsonFormatter().format(record))
    assert "ValueError: broken record" in payload["data"]["exception"]


def test_text_serializes_windows_and_posix_paths():
    windows_path = PureWindowsPath("C:/AISEn/data/output.json")
    posix_path = PurePosixPath("/tmp/AISEn/output.json")
    line = TextFormatter().format(
        make_record(data={
            "windows_path": windows_path,
            "posix_path": posix_path,
        })
    )
    assert f"windows_path={json.dumps(str(windows_path))}" in line
    assert f"posix_path={json.dumps(str(posix_path))}" in line


def test_json_serializes_nested_pathlike_values():
    payload = json.loads(
        JsonFormatter().format(
            make_record(data={
                "paths": {
                    "windows": PureWindowsPath("C:/AISEn/data/output.json"),
                    "posix": PurePosixPath("/tmp/AISEn/output.json"),
                }
            })
        )
    )
    assert payload["data"]["paths"] == {
        "windows": str(PureWindowsPath("C:/AISEn/data/output.json")),
        "posix": "/tmp/AISEn/output.json",
    }



def test_unknown_event_falls_back_without_dropping_the_log_record():
    record = make_record(event="made_up_event")

    with pytest.warns(RuntimeWarning, match="using external_log"):
        payload = json.loads(JsonFormatter().format(record))
    with pytest.warns(RuntimeWarning, match="using external_log"):
        line = TextFormatter().format(make_record(event="made_up_event"))

    assert payload["event"] == "external_log"
    assert payload["data"]["invalid_event"] == "made_up_event"
    assert 'event="external_log"' in line
    assert 'invalid_event="made_up_event"' in line


def test_log_formatters_still_reject_unknown_non_json_types():
    record = make_record(data={"unsupported": object()})
    with pytest.raises(TypeError, match="not JSON serializable"):
        TextFormatter().format(record)
    with pytest.raises(TypeError, match="not JSON serializable"):
        JsonFormatter().format(record)



def test_run_id_is_attached_to_json_and_text_records():
    run_id = new_run_id()
    token = set_run_id(run_id)
    try:
        record = make_record(event="ingest_started")
        assert RunIdFilter().filter(record) is True

        payload = json.loads(JsonFormatter().format(record))
        line = TextFormatter().format(record)

        assert payload["data"]["run_id"] == run_id
        assert f'run_id="{run_id}"' in line
    finally:
        reset_run_id(token)


def test_separate_ingestion_runs_receive_distinct_ids():
    first = new_run_id()
    second = new_run_id()

    assert first != second
    assert len(first) == 32
    assert len(second) == 32
