"""HTTP surface of the AISEn backend.

`app.py` holds the FastAPI application (`service.app:app`). `ranking.py` holds
`rank_results`, the ranking helper the ingestion CLI reuses for `--query`, and
the `SearchResult` / `SearchResponse` models it returns, so a caller can rank
without importing the application. `summaries.py` holds the Gemini summary
pipeline (`summarize_with_llm`, citation handling, no-results guidance).
`watch.py` is the `/ready` poller that runs as its own container. No module may
import `ingestion`.
"""
