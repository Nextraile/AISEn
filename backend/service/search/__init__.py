"""Search-side service modules: ranking, summaries, rate limiting and readiness.

Grouped so the HTTP layer (`service/main.py`) composes them without the ingestion CLI
depending on the FastAPI application.
"""
