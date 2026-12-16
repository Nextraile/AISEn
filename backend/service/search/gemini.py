"""Gemini adapter: reads `GEMINI_API_KEY` and `GEMINI_MODEL`, calls the model."""

import os

from service.search import prompt as prompt_module
from service.search.ranking import SearchResult


class GeminiSummary:
    """The real summary adapter. Reads `GEMINI_API_KEY` and `GEMINI_MODEL` at
    call time, so tests can set and clear them."""

    def __call__(self, query: str, results: list[SearchResult]) -> str:
        return summarize_with_llm(query, results)


def summarize_with_llm(query: str, results: list[SearchResult]) -> str:
    """Call Gemini. No automatic retry: failures become `LLMError` and the user retries."""
    api_key = os.getenv("GEMINI_API_KEY")
    model = os.getenv("GEMINI_MODEL")
    if not (api_key and model):
        raise prompt_module.LLMError("Ringkasan AI belum dikonfigurasi.")

    from google import genai
    from google.genai import errors as genai_errors

    try:
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model=model, contents=prompt_module.build_prompt(query, results)
        )
    except genai_errors.APIError as exc:
        if exc.code == 429:
            raise prompt_module.LLMError(
                "Kuota atau batas permintaan LLM tercapai. Coba lagi sebentar lagi."
            ) from exc
        if exc.code == 404:
            # Most often GEMINI_MODEL is wrong or the model was retired.
            raise prompt_module.LLMError(
                f"Model LLM '{model}' tidak ditemukan. Periksa nilai GEMINI_MODEL."
            ) from exc
        raise prompt_module.LLMError(
            f"Layanan LLM mengembalikan error ({exc.code}). Coba lagi."
        ) from exc

    text = (resp.text or "").strip()
    if not text:
        raise prompt_module.LLMError("LLM tidak menghasilkan ringkasan. Coba lagi.")
    return prompt_module.sanitize_citations(text, {r.rank for r in results})
