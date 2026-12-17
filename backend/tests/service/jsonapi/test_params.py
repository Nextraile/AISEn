"""Input-validation and configuration-through-environment tests for `service.jsonapi.params`."""

import importlib

import pytest
from fastapi.testclient import TestClient

from service import main as app
from tests.support.service_fakes import (
    FakeCollection,
    FakeModel,
    _no_history,
    make_client,
)

__all__ = ["_no_history"]

@pytest.mark.parametrize(
    "params",
    [
        {"filter[q]": ""},
        {"filter[q]": "   "},
        {"filter[q]": "kemiskinan", "filter[threshold]": app.THRESHOLD_MAX + 0.01},
        {"filter[q]": "kemiskinan", "filter[threshold]": app.THRESHOLD_MIN - 0.01},
        {},
    ],
)
def test_invalid_input_rejected(params):
    assert make_client([0.1]).get("/api/v1/journals", params=params).status_code == 422


def test_query_longer_than_512_rejected():
    response = make_client([0.1]).get("/api/v1/journals", params={"filter[q]": "a" * 513})
    assert response.status_code == 422
    assert response.json()["errors"][0]["source"]["pointer"] == "/filter/q"


def test_query_of_exactly_512_accepted():
    response = make_client([0.1]).get("/api/v1/journals", params={"filter[q]": "a" * 512})
    assert response.status_code == 200


def test_threshold_bounds_from_environment_are_used(monkeypatch):
    # The threshold bounds are now a deployment setting, not a dead constant.
    # Pydantic validates `ge`/`le` when the class is created, so the modules are
    # reloaded with the new environment: that is what proves the env value
    # actually reaches the request.
    from common import config as settings
    from service.jsonapi import params as jsonapi
    from service.search import hints, prompt

    monkeypatch.setenv("THRESHOLD_MIN", "0.4")
    monkeypatch.setenv("THRESHOLD_MAX", "0.5")
    monkeypatch.setenv("THRESHOLD_DEFAULT", "0.45")
    try:
        importlib.reload(settings)
        # `JournalParams` bounds live in `service.jsonapi.params` and are
        # captured at import, so it must reload with the new settings like
        # `app` does.
        importlib.reload(jsonapi)
        reloaded = importlib.reload(app)
        # `_summarize` reads `SETTINGS.summary_top_k` from `service.search.hints`,
        # so that module must reload too or it keeps the stale object.
        importlib.reload(hints)
        importlib.reload(prompt)
        reloaded.app.state.model = FakeModel()
        reloaded.app.state.collection = FakeCollection([0.1])
        reloaded.app.state.summarize = lambda q, r: "Ringkasan [1]"
        client = TestClient(reloaded.app)
        assert (
            client.get(
                "/api/v1/journals",
                params={"filter[q]": "x", "filter[threshold]": 0.45},
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/v1/journals",
                params={"filter[q]": "x", "filter[threshold]": 0.7},
            ).status_code
            == 422
        )
    finally:
        for name in ("THRESHOLD_MIN", "THRESHOLD_MAX", "THRESHOLD_DEFAULT"):
            monkeypatch.delenv(name, raising=False)
        importlib.reload(settings)
        importlib.reload(jsonapi)  # restore the module to its default state
        importlib.reload(app)  # restore the module to its default state
        importlib.reload(hints)
        importlib.reload(prompt)


def test_n_results_from_environment_is_used(monkeypatch):
    # `from common.config import SETTINGS` binds the object at import time, so
    # changing os.environ alone is not enough: the module must be reloaded too.
    # This is the order uvicorn/Compose use when the process really starts.
    from common import config as settings

    monkeypatch.setenv("SEARCH_N_RESULTS", "7")
    try:
        importlib.reload(settings)
        reloaded = importlib.reload(app)

        seen = {}

        class RecordingCollection(FakeCollection):
            def query(self, query_embeddings, n_results, include):
                seen["n_results"] = n_results
                return super().query(query_embeddings, n_results, include)

        reloaded.app.state.model = FakeModel()
        reloaded.app.state.collection = RecordingCollection([0.9])
        reloaded.app.state.summarize = lambda q, r: "Ringkasan [1]"
        TestClient(reloaded.app).get(
            "/api/v1/journals", params={"filter[q]": "x"}
        )

        assert reloaded.SETTINGS.n_results == 7
        assert seen["n_results"] == 7
    finally:
        monkeypatch.delenv("SEARCH_N_RESULTS", raising=False)
        importlib.reload(settings)
        importlib.reload(app)


def test_threshold_at_bounds_accepted():
    c = make_client([0.1])
    for t in (app.THRESHOLD_MIN, app.THRESHOLD_MAX):
        assert (
            c.get(
                "/api/v1/journals",
                params={"filter[q]": "x", "filter[threshold]": t},
            ).status_code
            == 200
        )
