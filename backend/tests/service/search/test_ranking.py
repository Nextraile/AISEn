"""Threshold-strictness and ranking tests for `service.search.ranking`."""

from service import main as app
from tests.support.service_fakes import _no_history, make_client

__all__ = ["_no_history"]

def test_higher_threshold_returns_fewer_results():
    c = make_client([0.1, 0.3, 0.5, 0.7])  # similarity 0.9, 0.7, 0.5, 0.3
    loose = c.get(
        "/api/v1/journals", params={"filter[q]": "x", "filter[threshold]": 0.3}
    ).json()
    strict = c.get(
        "/api/v1/journals", params={"filter[q]": "x", "filter[threshold]": 0.7}
    ).json()
    assert loose["meta"]["page"]["total"] == 4
    assert strict["meta"]["page"]["total"] == 2
    assert [r["meta"]["score"] for r in strict["data"]] == [0.9, 0.7]


def test_similarity_equal_to_threshold_still_passes():
    # distance 0.3 -> similarity 0.7; the float 1-0.3 must still pass at 0.7
    r = make_client([0.3]).get(
        "/api/v1/journals", params={"filter[q]": "x", "filter[threshold]": 0.7}
    )
    assert r.json()["meta"]["page"]["total"] == 1


def test_default_threshold_filters_at_measured_boundary():
    # distance 0.35 -> similarity 0.65: passes the calibrated default (0.60).
    body = make_client([0.35]).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    ).json()
    assert body["meta"]["threshold"] == app.THRESHOLD_DEFAULT
    assert body["meta"]["page"]["total"] == 1


def test_default_threshold_rejects_score_below_it():
    # distance 0.45 -> similarity 0.55: below the 0.60 default, so the result is
    # empty. This is the measured boundary: off-topic noise tops out at 0.559.
    body = make_client([0.45]).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    ).json()
    assert body["meta"]["threshold"] == app.THRESHOLD_DEFAULT
    assert body["meta"]["status"] == "no_results"
