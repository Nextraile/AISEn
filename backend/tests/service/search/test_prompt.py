"""Tests for `service.search.prompt`: prompt text, citations and the summary error type."""

from __future__ import annotations

import asyncio

import pytest

from service.search import hints, prompt as prompt_module
from service.search.ranking import SearchResult
from tests.support.service_fakes import _no_history

__all__ = ["_no_history"]


def _results(n=2):
    out = [
        SearchResult(
            rank=1,
            score=0.9,
            title="J1",
            authors="A",
            abstract="d",
            url="u",
            date="2021",
        ),
        SearchResult(
            rank=2,
            score=0.8,
            title="J2",
            authors="A",
            abstract="d",
            url="u",
            date="2021",
        ),
    ]
    return out[:n]


def test_combined_citations_are_split():
    # The model sometimes still writes [1, 2, 3]; the UI needs [1] [2] [3].
    out = prompt_module.sanitize_citations("A [1, 2, 3]. B [7].", {1, 2, 3})
    assert "[1] [2] [3]" in out
    assert "[7]" not in out
    assert "[1, 2, 3]" not in out


def test_prompt_contains_citation_rule_and_sources():
    prompt = prompt_module.build_prompt("kemiskinan", _results())
    assert "kemiskinan" in prompt
    assert "[1]" in prompt and "[2]" in prompt
    assert "180 kata" in prompt
    assert "jangan digabung" in prompt


def test_summarize_llm_error_becomes_summary_error():
    def broken(query: str, results: list[SearchResult]) -> str:
        raise prompt_module.LLMError("Kuota habis.")

    with pytest.raises(prompt_module.SummaryError, match="Kuota habis"):
        asyncio.run(
            hints._summarize(broken, "q", _results(1), timeout=1.0, top_k=1)
        )
