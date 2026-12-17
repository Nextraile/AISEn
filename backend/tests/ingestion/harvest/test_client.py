"""The OAI client: page-fetch retries and the bounded initial request."""

import pytest
import requests

from ingestion.harvest import client
from ingestion.reporting import ProgressReporter
from tests.ingestion.harvest.harvest_helpers import harvest_into


# ---------- client construction --------------------------------------------
def test_harvest_bounds_the_oai_request_with_a_timeout(tmp_path, monkeypatch):
    recorded = {}

    class FakeSickle:
        def __init__(self, endpoint, **kwargs):
            recorded["endpoint"] = endpoint
            recorded["kwargs"] = kwargs

        def ListRecords(self, **params):
            return iter([])

    import sickle

    monkeypatch.setattr(sickle, "Sickle", FakeSickle)
    harvest_into(tmp_path, target=1, records=None)

    assert client.settings.get().oai_request_timeout_seconds == 60
    assert (
        recorded["kwargs"]["timeout"]
        == client.settings.get().oai_request_timeout_seconds
    )


def test_harvest_initial_sickle_request_has_heartbeat(tmp_path, monkeypatch, caplog):
    from threading import Event
    import logging

    heartbeat_seen = Event()

    class Handler(logging.Handler):
        def emit(self, record):
            if record.getMessage() == "harvest progress":
                heartbeat_seen.set()

    handler = Handler()
    logger = logging.getLogger("aisen.ingest")
    logger.addHandler(handler)

    def blocked_default_records(endpoint, token=None):
        assert heartbeat_seen.wait(timeout=1), "initial OAI request had no heartbeat"
        return []

    original_heartbeat = ProgressReporter.heartbeat
    pulses = 0

    def pulsing_heartbeat(self, snapshot, wait=None):
        nonlocal pulses
        self.last_logged -= 1.0

        def on_demand(_seconds):
            nonlocal pulses
            pulses += 1
            return pulses > 2

        return original_heartbeat(self, snapshot, wait=on_demand)

    monkeypatch.setattr(ProgressReporter, "heartbeat", pulsing_heartbeat)
    monkeypatch.setattr(client, "_default_records", blocked_default_records)
    try:
        with caplog.at_level("INFO"):
            harvest_into(tmp_path, target=1, progress_interval_seconds=0.1)
    finally:
        logger.removeHandler(handler)


# ---------- page fetch retry ------------------------------------------------
class _PageClient:
    """A client whose `harvest` returns `response` or raises `errors` in order.

    Sickle's iterator reaches `_RepairingClient.harvest` once per page, so a fake
    client with the same surface is enough to drive the retry directly.
    """

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def harvest(self, **params):
        self.calls += 1
        outcome = self.responses.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

class _Page:
    def __init__(self, content=b"<OAI-PMH/>"):
        self.http_response = type("HTTP", (), {"content": content})()

def _connection_error():
    return requests.exceptions.ConnectionError("Read timed out.")

def _http_error(status):
    response = type("Resp", (), {"status_code": status})()
    return requests.exceptions.HTTPError(f"{status} error", response=response)

def _patch_sleep(monkeypatch):
    delays = []
    monkeypatch.setattr(client.time, "sleep", delays.append)
    return delays

def test_page_fetch_retries_a_connection_error_then_returns_the_page(monkeypatch, caplog):
    _patch_sleep(monkeypatch)
    page = _Page()
    wrapper = client._RepairingClient(_PageClient([_connection_error(), page]))

    with caplog.at_level("WARNING"):
        result = wrapper.harvest(verb="ListRecords", metadataPrefix="oai_dc")

    assert result is page
    retries = [r for r in caplog.records if r.event == "harvest_page_retry"]
    assert len(retries) == 1
    assert retries[0].levelname == "WARNING"
    assert retries[0].extra_data["page"] == 1
    assert retries[0].extra_data["attempt"] == 1
    assert retries[0].extra_data["error_type"] == "ConnectionError"
    assert retries[0].extra_data["token"] == "-"

def test_page_fetch_raises_after_max_attempts_naming_page_and_count(monkeypatch):
    _patch_sleep(monkeypatch)
    wrapper = client._RepairingClient(
        _PageClient([_connection_error() for _ in range(client.HARVEST_PAGE_ATTEMPTS)])
    )

    with pytest.raises(RuntimeError) as excinfo:
        wrapper.harvest(verb="ListRecords", metadataPrefix="oai_dc")

    assert "page 1" in str(excinfo.value)
    assert f"{client.HARVEST_PAGE_ATTEMPTS} attempts" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, requests.exceptions.ConnectionError)

def test_page_fetch_does_not_retry_no_records_match(monkeypatch):
    _patch_sleep(monkeypatch)
    from sickle.oaiexceptions import NoRecordsMatch

    inner = _PageClient([NoRecordsMatch("no records")])
    wrapper = client._RepairingClient(inner)

    with pytest.raises(NoRecordsMatch):
        wrapper.harvest(verb="ListRecords", metadataPrefix="oai_dc")

    assert inner.calls == 1

@pytest.mark.parametrize(
    "status, calls",
    [(400, 1), (503, 2)],
)
def test_page_fetch_retries_only_server_errors(monkeypatch, status, calls):
    _patch_sleep(monkeypatch)
    outcomes = [_http_error(status), _Page()]
    inner = _PageClient(outcomes)
    wrapper = client._RepairingClient(inner)

    if calls == 1:
        with pytest.raises(requests.exceptions.HTTPError):
            wrapper.harvest(verb="ListRecords", metadataPrefix="oai_dc")
    else:
        assert wrapper.harvest(verb="ListRecords", metadataPrefix="oai_dc") is not None

    assert inner.calls == calls

def test_page_fetch_success_makes_exactly_one_client_call(monkeypatch):
    delays = _patch_sleep(monkeypatch)
    inner = _PageClient([_Page()])
    wrapper = client._RepairingClient(inner)

    wrapper.harvest(verb="ListRecords", metadataPrefix="oai_dc")

    assert inner.calls == 1
    assert delays == []

def test_page_fetch_backoff_delays_double(monkeypatch):
    delays = _patch_sleep(monkeypatch)
    inner = _PageClient([_connection_error() for _ in range(client.HARVEST_PAGE_ATTEMPTS)])
    wrapper = client._RepairingClient(inner)

    with pytest.raises(RuntimeError):
        wrapper.harvest(verb="ListRecords", metadataPrefix="oai_dc")

    assert delays == [
        client.HARVEST_PAGE_RETRY_INITIAL_S * (2 ** index)
        for index in range(client.HARVEST_PAGE_ATTEMPTS - 1)
    ]
