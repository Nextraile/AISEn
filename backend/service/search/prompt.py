"""Prompt building, citation sanitising and the shared summary types.

Conventions in this file:

- Anything a student can read (summary, `guidance`, `summary_error`) is written
  in Indonesian. Everything a developer reads (logs, comments) is English.
"""

import re
from typing import Protocol

from common.log import configure_logging
from service.search.ranking import SearchResult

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
