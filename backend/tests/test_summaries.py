"""Tests for the summary seam in `service.summaries`.

`_summarize` is a pure function of its arguments: the caller passes `top_k`
and `timeout` and the summariser callable, so these tests drive it with a
fake summariser and literal values instead of touching `SETTINGS` or the
real Gemini client.

`service.summaries` is reachable through other tests calling
`importlib.reload`, so the module is looked up per call through the
`service` package rather than bound at import time.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from service.search import summaries
from service.search.ranking import SearchResult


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


def test_summarize_limits_results_to_top_k():
    seen: dict[str, list[int]] = {}

    def fake(query: str, results: list[SearchResult]) -> str:
        seen["ranks"] = [r.rank for r in results]
        return "ringkasan"

    out = asyncio.run(
        summaries._summarize(fake, "q", _results(5), timeout=1.0, top_k=2)
    )

    assert out == "ringkasan"
    assert seen["ranks"] == [1, 2]


def test_summarize_timeout_becomes_summary_error():
    def slow(query: str, results: list[SearchResult]) -> str:
        time.sleep(0.3)
        return "terlambat"

    with pytest.raises(summaries.SummaryError, match="tepat waktu"):
        asyncio.run(
            summaries._summarize(slow, "q", _results(1), timeout=0.05, top_k=1)
        )


def test_summarize_llm_error_becomes_summary_error():
    def broken(query: str, results: list[SearchResult]) -> str:
        raise summaries.LLMError("Kuota habis.")

    with pytest.raises(summaries.SummaryError, match="Kuota habis"):
        asyncio.run(
            summaries._summarize(broken, "q", _results(1), timeout=1.0, top_k=1)
        )


def test_gemini_summary_requires_api_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    with pytest.raises(summaries.LLMError, match="belum dikonfigurasi"):
        summaries.GeminiSummary()("x", _results(1))
