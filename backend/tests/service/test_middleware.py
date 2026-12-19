"""Tests for the request-id, header, CSP and 500 handler middleware in `service.middleware`."""

from service import main as app
from tests.support.service_fakes import _no_history, make_client

__all__ = ["_no_history"]

def test_request_id_is_echoed():
    response = make_client([0.1]).get("/health", headers={"X-Request-ID": "abc123"})
    assert response.headers["X-Request-ID"] == "abc123"

def test_invalid_request_id_is_not_echoed():
    response = make_client([0.1]).get("/health", headers={"X-Request-ID": "bad id!"})
    assert response.headers["X-Request-ID"] != "bad id!"
    assert response.headers["X-Request-ID"]

def test_security_headers_on_health():
    response = make_client([0.1]).get("/health")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"

def test_content_security_policy_on_health():
    response = make_client([0.1]).get("/health")
    policy = response.headers["Content-Security-Policy"]
    assert "default-src 'self'" in policy
    assert "frame-ancestors 'none'" in policy

def test_unhandled_error_returns_request_id():
    client = make_client([0.1], raise_server_exceptions=False)
    app.app.state.collection = None  # makes /api/v1/journals raise AttributeError

    response = client.get("/health")  # sanity: unrelated route still fine
    assert response.status_code == 200

    response = client.get(
        "/api/v1/journals",
        params={"filter[q]": "x"},
        headers={"X-Request-ID": "boom1"},
    )
    assert response.status_code == 500
    assert response.json()["errors"][0]["meta"]["request_id"] == "boom1"

def test_metadata_without_identity_is_a_500():
    # A row with neither oai_identifier nor url is a server-side fault, not a skip.
    r = make_client([0.1], metadatas=[{"title": "Hanya judul"}]).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    )
    assert r.status_code == 500
    assert r.headers["content-type"] == "application/vnd.api+json"
    body = r.json()
    assert body["errors"][0]["code"] == "missing_identity"
    assert "data" not in body

def test_none_metadata_is_a_500():
    # Chroma returns metadata=None for a document with no metadata at all.
    r = make_client([0.1], metadatas=[None]).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    )
    assert r.status_code == 500
    assert r.headers["content-type"] == "application/vnd.api+json"
    body = r.json()
    assert body["errors"][0]["code"] == "missing_identity"
    assert "data" not in body

def test_journals_missing_identity_returns_500():
    r = make_client(
        [0.1], metadatas=[{"title": "Hanya judul"}],
        raise_server_exceptions=False,
    ).get("/api/v1/journals", params={"filter[q]": "x"})
    assert r.status_code == 500
    assert r.headers["content-type"].startswith("application/vnd.api+json")
    body = r.json()
    assert body["errors"][0]["code"] == "missing_identity"
    assert "data" not in body

def test_journals_url_identity_without_path_is_a_500():
    r = make_client([0.1], metadatas=[{"title": "Bare", "url": "https://example.org"}]).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    )
    assert r.status_code == 500
    assert r.headers["content-type"] == "application/vnd.api+json"
    body = r.json()
    assert body["errors"][0]["code"] == "missing_identity"
    assert "data" not in body
