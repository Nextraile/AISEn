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
