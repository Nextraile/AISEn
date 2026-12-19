"""Gemini adapter tests for `service.search.gemini`."""

import pytest
from google.genai import errors as genai_errors

from service import main as app
from service.search import gemini, prompt
from tests.support.service_fakes import _no_history

__all__ = ["_no_history"]


class _FakeModels:
    def __init__(self, behavior):
        self.behavior = behavior

    def generate_content(self, model, contents):
        return self.behavior()


class _FakeClient:
    def __init__(self, behavior):
        self.models = _FakeModels(behavior)


def _patch_client(monkeypatch, behavior):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GEMINI_MODEL", "m")
    from google import genai

    monkeypatch.setattr(genai, "Client", lambda api_key: _FakeClient(behavior))


def _results(n):
    return [
        app.SearchResult(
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


def test_llm_not_configured(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    with pytest.raises(app.LLMError, match="belum dikonfigurasi"):
        app.summarize_with_llm("x", [])


def test_llm_429_becomes_quota_message(monkeypatch):
    def raise_429():
        raise genai_errors.APIError(429, {"error": {"message": "quota"}})

    _patch_client(monkeypatch, raise_429)
    with pytest.raises(app.LLMError, match="Kuota"):
        app.summarize_with_llm("x", _results(2))


def test_llm_404_points_at_model_setting(monkeypatch):
    # A 404 usually means GEMINI_MODEL is wrong; the message must point there.
    def raise_404():
        raise genai_errors.APIError(404, {"error": {"message": "model not found"}})

    _patch_client(monkeypatch, raise_404)
    with pytest.raises(app.LLMError, match="GEMINI_MODEL"):
        app.summarize_with_llm("x", _results(2))


def test_llm_empty_text_counts_as_failure(monkeypatch):
    class Resp:
        text = "   "

    _patch_client(monkeypatch, lambda: Resp())
    with pytest.raises(app.LLMError, match="tidak menghasilkan"):
        app.summarize_with_llm("x", _results(2))


def test_llm_success_and_invalid_citations_dropped(monkeypatch):
    class Resp:
        text = "Kemiskinan menurun [1][2]. Klaim lain [7]."

    _patch_client(monkeypatch, lambda: Resp())
    out = app.summarize_with_llm("x", _results(2))
    assert "[1]" in out and "[2]" in out
    assert "[7]" not in out


def test_gemini_summary_requires_api_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    with pytest.raises(prompt.LLMError, match="belum dikonfigurasi"):
        gemini.GeminiSummary()("x", _results(1))
