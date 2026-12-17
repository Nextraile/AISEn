"""Rate-limiting tests for `service.search.ratelimit`."""

import importlib

from fastapi.testclient import TestClient

from service import main as app
from service.search.ratelimit import SlidingWindowLimiter
from tests.support.service_fakes import (
    FakeCollection,
    FakeModel,
    _no_history,
    make_client,
)

__all__ = ["_no_history"]

def test_rate_limit_exceeded_returns_429_jsonapi_error():
    client = make_client([0.1])
    for _ in range(60):
        assert client.get("/api/v1/journals", params={"filter[q]": "x"}).status_code == 200
    r = client.get("/api/v1/journals", params={"filter[q]": "x"})
    assert r.status_code == 429
    assert r.headers["content-type"] == "application/vnd.api+json"
    assert r.json()["errors"][0]["code"] == "rate_limited"
    assert int(r.headers["retry-after"]) >= 1


def test_rate_limit_can_be_disabled(monkeypatch):
    from common import config as settings

    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "0")
    try:
        importlib.reload(settings)
        reloaded = importlib.reload(app)
        reloaded.app.state.model = FakeModel()
        reloaded.app.state.collection = FakeCollection([0.1])
        reloaded.app.state.summarize = lambda q, r: "Ringkasan [1]"
        client = TestClient(reloaded.app)
        for _ in range(70):
            assert client.get("/api/v1/journals", params={"filter[q]": "x"}).status_code == 200
    finally:
        monkeypatch.delenv("RATE_LIMIT_PER_MINUTE", raising=False)
        importlib.reload(settings)
        importlib.reload(app)


def test_health_not_rate_limited(monkeypatch):
    from common import config as settings

    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "1")
    try:
        importlib.reload(settings)
        reloaded = importlib.reload(app)
        client = TestClient(reloaded.app)
        for _ in range(5):
            assert client.get("/health").status_code == 200
    finally:
        monkeypatch.delenv("RATE_LIMIT_PER_MINUTE", raising=False)
        importlib.reload(settings)
        importlib.reload(app)


def test_llm_rate_limit_returns_list_only_without_calling_llm(monkeypatch):
    from common import config as settings

    monkeypatch.setenv("RATE_LIMIT_LLM_PER_MINUTE", "1")
    calls = []

    def spy(q, r):
        calls.append(q)
        return "Ringkasan [1]"

    try:
        importlib.reload(settings)
        reloaded = importlib.reload(app)
        reloaded.app.state.model = FakeModel()
        reloaded.app.state.collection = FakeCollection([0.1])
        reloaded.app.state.summarize = spy
        client = TestClient(reloaded.app)
        first = client.get("/api/v1/journals", params={"filter[q]": "x"})
        second = client.get("/api/v1/journals", params={"filter[q]": "x"})
        assert first.status_code == 200 and first.json()["meta"]["status"] == "full"
        assert second.status_code == 200
        assert second.json()["meta"]["status"] == "list_only"
        assert "batas" in second.json()["meta"]["summary_error"].lower()
        assert len(calls) == 1
    finally:
        monkeypatch.delenv("RATE_LIMIT_LLM_PER_MINUTE", raising=False)
        importlib.reload(settings)
        importlib.reload(app)


def test_rate_limiter_drops_expired_key_entry():
    limiter = SlidingWindowLimiter(1, window=60.0, max_keys=10)
    allowed, _ = limiter.check("ip-a", now=100.0)
    assert allowed
    # Window elapsed; a fresh check is allowed and key must not linger.
    allowed, _ = limiter.check("ip-a", now=200.0)
    assert allowed
    assert len(limiter._hits) == 1


def test_rate_limiter_caps_tracked_keys():
    limiter = SlidingWindowLimiter(1, window=60.0, max_keys=3)
    for i in range(20):
        allowed, _ = limiter.check(f"ip-{i}", now=100.0 + i)
        assert allowed
        assert len(limiter._hits) <= 3


def test_requests_below_limit_are_unaffected():
    client = make_client([0.1])
    for _ in range(5):
        assert client.get("/api/v1/journals", params={"filter[q]": "x"}).status_code == 200
