"""Probe tests for `service.watch.probe`."""

import json

import pytest

from service.watch import loop, notify, probe


class FakeResponse:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self, amount=-1):
        return json.dumps(self.payload).encode("utf-8")


class RawResponse(FakeResponse):
    """Returns the body verbatim, so a non-JSON `/ready` page can be replayed."""

    def read(self, amount=-1):
        return self.payload


def test_probe_returns_oai_sync_failure_from_ready(monkeypatch):
    failure = {
        "status": "blocked",
        "kind": "oai_record",
        "error_type": "OAIRecordError",
        "error": "OAI_RECORD_BLOCKED: broken source record",
    }
    monkeypatch.setattr(
        probe.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse({
            "status": "ok",
            "oai_sync_failure": failure,
        }),
    )

    healthy, detail, reported = probe.probe()

    assert healthy is True
    assert detail == "status=200"
    assert reported == failure


def test_unparseable_ready_body_does_not_clear_known_sync_failure(monkeypatch):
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

    # A 200 whose body is not JSON says nothing about the blocked record, so the
    # watcher must stay silent instead of reporting a blockage that never cleared.
    monkeypatch.setattr(
        probe.urllib.request,
        "urlopen",
        lambda *args, **kwargs: RawResponse(b"<html>proxy error</html>", status=200),
    )

    healthy, detail, reported = probe.probe()
    assert healthy is True
    assert detail == "status=200 body=non-JSON response"
    assert reported is probe.UNKNOWN

    assert loop._observe_sync_failure(reported, signature) == signature
    assert len(messages) == 1


def test_unreachable_ready_does_not_clear_known_sync_failure(monkeypatch):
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

    # A timeout, refused connection or DNS failure means the API could not be
    # reached at all, so nothing is known about the blocked record. It must not
    # be reported as "blockage cleared" when the operator relies on it most.
    def raise_timeout(*args, **kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr(probe.urllib.request, "urlopen", raise_timeout)

    healthy, detail, reported = probe.probe()
    assert healthy is False
    assert detail == "error=TimeoutError: timed out"
    assert reported is probe.UNKNOWN

    assert loop._observe_sync_failure(reported, signature) == signature
    assert len(messages) == 1


def test_parsed_ready_body_without_failure_keys_still_clears(monkeypatch):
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

    monkeypatch.setattr(
        probe.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse({"status": "ok"}),
    )

    healthy, detail, reported = probe.probe()
    assert healthy is True
    assert reported is None

    assert loop._observe_sync_failure(reported, signature) is None
    assert len(messages) == 2
    assert "cleared" in messages[1].lower()


def test_env_seconds_names_the_variable(monkeypatch):
    monkeypatch.setenv("WATCH_INTERVAL_SECONDS", "soon")

    with pytest.raises(SystemExit) as excinfo:
        probe._env_seconds("WATCH_INTERVAL_SECONDS", "30")

    assert "WATCH_INTERVAL_SECONDS" in str(excinfo.value)
    assert "soon" in str(excinfo.value)

    monkeypatch.delenv("WATCH_INTERVAL_SECONDS", raising=False)
    assert probe._env_seconds("WATCH_INTERVAL_SECONDS", "30") == 30.0
