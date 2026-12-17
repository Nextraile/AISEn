"""Media-type negotiation tests for `service.jsonapi.media`."""

from tests.support.service_fakes import _no_history, make_client

__all__ = ["_no_history"]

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
