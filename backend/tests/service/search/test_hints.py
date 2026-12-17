"""Guidance and no-results tests for `service.search.hints`."""

from __future__ import annotations

import asyncio
from threading import Event

import pytest

from service.search import hints, prompt
from service.search.ranking import SearchResult
from tests.support.service_fakes import _no_history, make_client

__all__ = ["_no_history"]


def _results(n: int) -> list[SearchResult]:
    return [
        SearchResult(
            rank=i,
            score=0.9,
            title=f"J{i}",
            authors="A",
            abstract="d",
            url="u",
            date="2021",
        )
        for i in range(1, n + 1)
    ]

def test_no_result_includes_guidance():
    r = make_client([0.9, 0.8]).get(
        "/api/v1/journals", params={"filter[q]": "x", "filter[threshold]": 0.5}
    )
    body = r.json()
    assert r.status_code == 200
    assert body["meta"]["status"] == "no_results"
    assert body["meta"]["page"]["total"] == 0 and body["data"] == []
    assert body["meta"]["guidance"] and body["meta"]["summary"] is None


def test_no_results_report_best_score():
    # distance 0.9 -> similarity 0.099...; threshold 0.5 passes nothing.
    body = make_client([0.9]).get(
        "/api/v1/journals", params={"filter[q]": "x", "filter[threshold]": 0.5}
    ).json()
    assert body["meta"]["best_score"] == 0.1
    assert "ambang kemiripan 0.50" in body["meta"]["guidance"][0]
    assert "0.10" in body["meta"]["guidance"][1]
    # Relevance is not negotiable: never suggest lowering the threshold.
    assert not any("turunkan threshold" in a.lower() for a in body["meta"]["guidance"])


def test_empty_db_does_not_suggest_lowering_threshold():
    body = make_client([]).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    ).json()
    assert body["meta"]["status"] == "no_results"
    assert body["meta"]["best_score"] is None
    assert "Belum ada dokumen" in body["meta"]["guidance"][0]


def test_full_result_leaves_best_score_empty():
    body = make_client([0.1]).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    ).json()
    assert body["meta"]["best_score"] is None


def test_summarize_limits_results_to_top_k():
    seen: dict[str, list[int]] = {}

    def fake(query: str, results: list[SearchResult]) -> str:
        seen["ranks"] = [r.rank for r in results]
        return "ringkasan"

    out = asyncio.run(
        hints._summarize(fake, "q", _results(5), timeout=1.0, top_k=2)
    )

    assert out == "ringkasan"
    assert seen["ranks"] == [1, 2]


def test_summarize_timeout_becomes_summary_error():
    never_set = Event()

    def slow(query: str, results: list[SearchResult]) -> str:
        never_set.wait(timeout=5)
        return "terlambat"

    with pytest.raises(prompt.SummaryError, match="tepat waktu"):
        asyncio.run(
            hints._summarize(slow, "q", _results(1), timeout=0.05, top_k=1)
        )
