"""No-results guidance and the timed, error-translating summary step."""

import asyncio

from starlette.concurrency import run_in_threadpool

from service.search import prompt as prompt_module
from service.search.ranking import SearchResult

GUIDANCE = [
    "Coba kalimat yang lebih spesifik.",
    "Perluas topik pencarian.",
]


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
    summarize: prompt_module.Summary,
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
        prompt_module.log.warning(
            "LLM timed out",
            extra={"event": "service_llm_timeout", "extra_data": {"timeout": "{}s".format(timeout)}},
        )
        raise prompt_module.SummaryError("LLM tidak merespons tepat waktu. Coba lagi.") from None
    except prompt_module.LLMError as exc:
        prompt_module.log.warning("LLM failed", extra={"event": "service_llm_failed", "extra_data": {"reason": str(exc)}})
        raise prompt_module.SummaryError(str(exc)) from exc
    except Exception:
        prompt_module.log.exception("LLM failed", extra={"event": "service_llm_unexpected_failure", "extra_data": {"reason": "unexpected error"}})
        raise prompt_module.SummaryError("Ringkasan gagal dibuat. Coba lagi.") from None
