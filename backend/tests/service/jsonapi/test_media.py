"""Media-type negotiation tests for `service.jsonapi.media`."""

import numpy as np
import pytest
from fastapi.testclient import TestClient

from tests.support.service_fakes import _no_history, make_client

__all__ = ["_no_history"]


class _Model:
    def encode(self, text):
        return np.array([1.0, 0.0])


class _Collection:
    metadata = {"hnsw:space": "cosine"}

    def query(self, query_embeddings, n_results, include):
        return {
            "metadatas": [[{"title": "T", "url": "http://x/1.pdf"}]],
            "distances": [[0.1]],
        }

    def count(self):
        return 1


def _client():
    from service import main as service_app

    service_app.app.state.model = _Model()
    service_app.app.state.collection = _Collection()
    service_app.app.state.summarize = lambda q, r: "Ringkasan [1]"
    service_app._request_limiter.reset()
    service_app._llm_limiter.reset()
    return TestClient(service_app.app)


def test_journals_415_on_parameterised_content_type():
    r = make_client([0.1]).get(
        "/api/v1/journals",
        params={"filter[q]": "x"},
        headers={"Content-Type": "application/vnd.api+json; charset=utf-8"},
    )
    assert r.status_code == 415
    assert r.headers["content-type"].startswith("application/vnd.api+json")
    assert r.json()["errors"][0]["status"] == "415"

def test_journals_406_on_unusable_accept():
    r = make_client([0.1]).get(
        "/api/v1/journals",
        params={"filter[q]": "x"},
        headers={"Accept": "text/html"},
    )
    assert r.status_code == 406
    assert r.json()["errors"][0]["status"] == "406"


def test_406_on_unusable_accept():
    response = _client().get(
        "/api/v1/journals", params={"filter[q]": "x"}, headers={"Accept": "text/html"}
    )
    assert response.status_code == 406
    assert response.json()["errors"][0]["code"] == "not_acceptable"


def test_415_on_parameterised_content_type():
    response = _client().get(
        "/api/v1/journals",
        params={"filter[q]": "x"},
        headers={"Content-Type": "application/vnd.api+json; charset=utf-8"},
    )
    assert response.status_code == 415
    assert response.json()["errors"][0]["code"] == "unsupported_media_type"
