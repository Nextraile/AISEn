"""Marker-to-watcher tests for `service.watch.loop`."""

from service.watch import loop, notify
from tests.support.service_fakes import (
    _no_history,
    _write_sync_failure_marker,
    make_client,
)

__all__ = ["_no_history", "_write_sync_failure_marker"]


def test_real_marker_file_notifies_the_watcher(tmp_path, monkeypatch):
    _write_sync_failure_marker(tmp_path, monkeypatch)
    body = make_client([0.1]).get("/ready").json()

    messages = []
    monkeypatch.setattr(notify, "notify", messages.append)

    signature = loop._observe_sync_failure(body["oai_sync_failure"], None)
    assert signature is not None
    assert len(messages) == 1 and "BLOCKED" in messages[0]


def test_cleared_marker_stops_the_watcher(tmp_path, monkeypatch):
    _marker, _written = _write_sync_failure_marker(tmp_path, monkeypatch)
    body = make_client([0.1]).get("/ready").json()
    messages = []
    monkeypatch.setattr(notify, "notify", messages.append)
    signature = loop._observe_sync_failure(body["oai_sync_failure"], None)

    assert loop._observe_sync_failure(None, signature) is None
    assert len(messages) == 2 and "cleared" in messages[1].lower()


def test_watch_alerts_once_for_persistent_oai_sync_failure_and_on_recovery(monkeypatch):
    messages = []
    monkeypatch.setattr(notify, "notify", messages.append)
    failure = {
        "status": "blocked",
        "kind": "oai_record",
        "error_type": "OAIRecordError",
        "error": "OAI_RECORD_BLOCKED: broken source record",
        "occurred_at": "2026-11-30T00:00:00+00:00",
    }

    signature = loop._observe_sync_failure(failure, None)
    assert signature is not None
    assert len(messages) == 1
    assert "BLOCKED" in messages[0]

    # A daily retry rewrites the timestamp but not the actual failure. Do not
    # spam the webhook with the same unresolved record on every poll.
    repeated = dict(failure, occurred_at="2026-12-01T00:00:00+00:00")
    assert loop._observe_sync_failure(repeated, signature) == signature
    assert len(messages) == 1

    assert loop._observe_sync_failure(None, signature) is None
    assert len(messages) == 2
    assert "cleared" in messages[1].lower()


def test_unreadable_failure_marker_does_not_alert(monkeypatch):
    messages = []
    monkeypatch.setattr(notify, "notify", messages.append)
    # `service/main.py` synthesises this when the marker file exists but cannot be read
    # or parsed. It carries the raw OSError text, so it changes on every poll.
    unreadable = {
        "status": "unknown",
        "kind": "oai_record",
        "error": "Could not read OAI sync failure marker: "
        "[Errno 13] Permission denied: 'data/oai_sync_failure.json'",
    }

    assert loop._observe_sync_failure(unreadable, None) is None
    assert len(messages) == 0


def test_unreadable_failure_marker_does_not_clear_known_sync_failure(monkeypatch):
    messages = []
    monkeypatch.setattr(notify, "notify", messages.append)
    failure = {
        "status": "blocked",
        "kind": "oai_record",
        "error_type": "OAIRecordError",
        "error": "OAI_RECORD_BLOCKED: broken source record",
    }
    signature = loop._observe_sync_failure(failure, None)
    assert signature is not None
    assert len(messages) == 1

    # The marker could not be read, so nothing says the real blockage cleared.
    unreadable = {
        "status": "unknown",
        "kind": "oai_record",
        "error": "Could not read OAI sync failure marker: "
        "[Errno 13] Permission denied: 'data/oai_sync_failure.json'",
    }

    assert loop._observe_sync_failure(unreadable, signature) == signature
    assert len(messages) == 1


def test_unreadable_marker_does_not_block_genuine_recovery(monkeypatch):
    messages = []
    monkeypatch.setattr(notify, "notify", messages.append)
    failure = {
        "status": "blocked",
        "kind": "oai_record",
        "error_type": "OAIRecordError",
        "error": "OAI_RECORD_BLOCKED: broken source record",
    }
    signature = loop._observe_sync_failure(failure, None)
    assert signature is not None
    assert len(messages) == 1

    # A readable marker with no failure still clears the blockage.
    assert loop._observe_sync_failure(None, signature) is None
    assert len(messages) == 2
    assert "cleared" in messages[1].lower()
