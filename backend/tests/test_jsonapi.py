import json

import numpy as np
import pytest
from fastapi.testclient import TestClient

from service.jsonapi.errors import JSONAPI_MEDIA_TYPE, error_response
from service.jsonapi.resources import journal_id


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


def test_error_response_builds_valid_envelope():
    response = error_response(
        422,
        "invalid_query_parameter",
        "Unprocessable Entity",
        "bad",
        {"pointer": "/filter/q"},
    )
    assert response.status_code == 422
    assert response.media_type == JSONAPI_MEDIA_TYPE
    body = json.loads(response.body)
    assert body == {
        "jsonapi": {"version": "1.1"},
        "errors": [
            {
                "status": "422",
                "code": "invalid_query_parameter",
                "title": "Unprocessable Entity",
                "detail": "bad",
                "source": {"pointer": "/filter/q"},
            }
        ],
    }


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


@pytest.mark.parametrize(
    "metadata, expected",
    [
        ({"oai_identifier": "oai:eprints2.undip.ac.id:12345"}, "12345"),
        ({"oai_identifier": "other-id"}, "other-id"),
        ({"url": "https://eprints2.undip.ac.id/id/eprint/9/"}, "9"),
        ({"url": "http://what.ever.it.is/file.pdf"}, "file"),
    ],
)
def test_journal_id_resolves_each_branch(metadata, expected):
    assert journal_id(metadata) == expected


def test_journal_id_without_identity_raises():
    with pytest.raises(ValueError):
        journal_id({"title": "only title"})
