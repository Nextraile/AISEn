"""Summary step: prompt building, citation sanitising and the Gemini call.

Conventions in this file:

- Anything a student can read (summary, `guidance`, `summary_error`) is written
  in Indonesian. Everything a developer reads (logs, comments) is English.
"""

import asyncio
import os
import re
from typing import Protocol

from starlette.concurrency import run_in_threadpool

from common.log import configure_logging
from service.search.ranking import SearchResult

GUIDANCE = [
    "Coba kalimat yang lebih spesifik.",
    "Perluas topik pencarian.",
]

log = configure_logging("aisen.search")


class LLMError(Exception):
    """The message is shown to users, so write it in Indonesian."""


class SummaryError(Exception):
    """Internal signal: the summary step failed, mapped to `summary_error`."""


class Summary(Protocol):
    """The summary step: turns the query and results into a short answer."""

    def __call__(self, query: str, results: list[SearchResult]) -> str: ...


PROMPT_TEMPLATE = (
    "Anda adalah asisten riset. Tulis ringkasan singkat dalam bahasa Indonesia "
    "tentang isi, temuan utama, atau pola yang muncul dari jurnal yang disajikan. "
    "Gunakan HANYA sumber di bawah ini; jangan menambah fakta atau angka. "
    "Panjang maksimal 3 paragraf dan 180 kata. Utamakan poin paling relevan, "
    "hindari pengantar panjang dan jangan mengulang judul jurnal. "
    "Setiap klaim faktual wajib memiliki sitasi [n] sesuai nomor sumber. "
    "Tulis sitasi satu per satu, misalnya [1] [2] [3], jangan digabung "
    "menjadi satu kurung seperti [1, 2, 3]. "
    "Gunakan Markdown sederhana hanya untuk penekanan penting (**teks**) bila perlu. "
    "Jika sumber tidak cukup, katakan secara singkat.\n\n"
    "Pertanyaan pengguna: {query}\n\nSumber jurnal:\n{sources}"
)


def build_prompt(query: str, results: list[SearchResult]) -> str:
    sources = "\n\n".join(f"[{r.rank}] {r.title}\n{r.abstract}" for r in results)
    return PROMPT_TEMPLATE.format(query=query, sources=sources)


_CITATION = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]")


def sanitize_citations(text: str, valid: set[int]) -> str:
    """Drop citations whose number is not among the sources sent to the LLM.

    Combined citations such as [1, 2, 3] are split into [1] [2] [3] so each
    number can be clicked separately in the UI.
    """

    def keep(match: re.Match) -> str:
        numbers = [int(n) for n in match.group(1).split(",")]
        kept = [n for n in numbers if n in valid]
        dropped = [n for n in numbers if n not in valid]
        if dropped:
            log.warning("dropped invalid citations", extra={"event": "service_citations_dropped", "extra_data": {"citations": dropped}})
        return " ".join(f"[{n}]" for n in kept)

    return _CITATION.sub(keep, text)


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
        raise LLMError("Ringkasan AI belum dikonfigurasi.")

    from google import genai
    from google.genai import errors as genai_errors

    try:
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model=model, contents=build_prompt(query, results)
        )
    except genai_errors.APIError as exc:
        if exc.code == 429:
            raise LLMError(
                "Kuota atau batas permintaan LLM tercapai. Coba lagi sebentar lagi."
            ) from exc
        if exc.code == 404:
            # Most often GEMINI_MODEL is wrong or the model was retired.
            raise LLMError(
                f"Model LLM '{model}' tidak ditemukan. Periksa nilai GEMINI_MODEL."
            ) from exc
        raise LLMError(
            f"Layanan LLM mengembalikan error ({exc.code}). Coba lagi."
        ) from exc

    text = (resp.text or "").strip()
    if not text:
        raise LLMError("LLM tidak menghasilkan ringkasan. Coba lagi.")
    return sanitize_citations(text, {r.rank for r in results})


def _no_results_hints(
    threshold: float, distances: list
) -> tuple[float | None, list[str]]:
    """Explain an empty result set without ever suggesting a lower threshold."""
    if not distances:
        return None, ["Belum ada dokumen terindeks di basis data."]
    best = round(1.0 - distances[0], 6)
    return best, [
        f"Tidak ada jurnal yang mencapai ambang kemiripan {threshold:.2f}.",
        f"Kemiripan tertinggi yang ditemukan: {best:.2f}.",
        *GUIDANCE,
    ]


async def _summarize(
    summarize: Summary,
    query: str,
    results: list[SearchResult],
    timeout: float,
    top_k: int,
) -> str:
    """Run the summary step with a timeout, translating failures for the user."""
    try:
        return await asyncio.wait_for(
            run_in_threadpool(summarize, query, results[:top_k]),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        log.warning(
            "LLM timed out",
            extra={"event": "service_llm_timeout", "extra_data": {"timeout": "{}s".format(timeout)}},
        )
        raise SummaryError("LLM tidak merespons tepat waktu. Coba lagi.") from None
    except LLMError as exc:
        log.warning("LLM failed", extra={"event": "service_llm_failed", "extra_data": {"reason": str(exc)}})
        raise SummaryError(str(exc)) from exc
    except Exception:
        log.exception("LLM failed", extra={"event": "service_llm_unexpected_failure", "extra_data": {"reason": "unexpected error"}})
        raise SummaryError("Ringkasan gagal dibuat. Coba lagi.") from None
