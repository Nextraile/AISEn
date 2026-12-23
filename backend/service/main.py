"""HTTP API for the Undip semantic search demo.

Conventions in this file:

- Wire format keys are English (`rank`, `score`, `title`, ...); values stay
  Indonesian. Internal names stay English too.
- Anything a student can read (summary, `guidance`, `summary_error`) is written
  in Indonesian. Everything a developer reads (logs, comments) is English.
"""

import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

import chromadb
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from common.config import SETTINGS
from common.model_loader import load_embedding_model

from service import bookkeeping, schemas
from service.bookkeeping import _last_ingest, _last_oai_sync_failure
from service.jsonapi import params as jsonapi_params
from service.jsonapi.errors import error_response
from service.jsonapi.media import (
    JSONAPI_MEDIA_TYPE,
    MediaTypeError,
    check_media_types,
)
from service.jsonapi.params import bind_journals_params
from service.jsonapi.resources import journal_id, journal_links

THRESHOLD_DEFAULT = jsonapi_params._THRESHOLD_DEFAULT
THRESHOLD_MAX = jsonapi_params._THRESHOLD_MAX
THRESHOLD_MIN = jsonapi_params._THRESHOLD_MIN
from service.middleware import (
    media_type_error,
    request_context,
    unhandled_exception,
)
from service.openapi import _custom_openapi
from service.search.ratelimit import SlidingWindowLimiter
from service.search.ranking import SearchResult, rank_results
from service.search.readiness import check_collection
from service.search.gemini import GeminiSummary, summarize_with_llm
from service.search.hints import GUIDANCE, _no_results_hints, _summarize
from service.search.prompt import (
    LLMError, SummaryError, build_prompt, log, sanitize_citations,
)

# Threshold bounds are re-exported from `service.jsonapi`, where
# `JournalParams` captures them; tests read them from here.
APP_VERSION = "0.3.0"

BOOKKEEPING_DIR, HISTORY_PATH, OAI_SYNC_FAILURE_PATH = bookkeeping.resolve_paths()


def _uptime_seconds(target_app: FastAPI) -> float | None:
    started = getattr(target_app.state, "started_at", None)
    return None if started is None else round(time.monotonic() - started, 1)


def _log_configuration() -> None:
    log.info(
        "configuration",
        extra={"event": "service_configuration", "extra_data": {
            "model": SETTINGS.model_name,
            "collection": SETTINGS.collection_name,
            "db": SETTINGS.db_path,
            "n_results": SETTINGS.n_results,
            "threshold": SETTINGS.threshold_default,
            "llm_timeout": "{}s".format(SETTINGS.llm_timeout_seconds),
            "log_level": SETTINGS.log_level,
            "log_format": SETTINGS.log_format,
        }},
    )


def _log_collection_health(collection, health) -> None:
    """Emit one startup warning per problem `check_collection` found."""
    metadata = collection.metadata or {}
    for problem in health.problems:
        if problem == "collection unavailable":
            continue  # `_open_collection` already failed before reaching here
        if problem.startswith("collection is empty"):
            log.warning(
                "collection is EMPTY, every search will return no_results even "
                "though the startup checks pass",
                extra={"event": "service_collection_empty", "extra_data": {
                    "collection": SETTINGS.collection_name,
                    "fix": "python -m ingestion --all (or the tools profile)",
                }},
            )
        elif problem.startswith("collection does not use hnsw:space=cosine"):
            log.warning(
                "collection does not use cosine space, similarity scores are meaningless",
                extra={"event": "service_collection_metric_mismatch", "extra_data": {
                    "collection": SETTINGS.collection_name,
                    "hnsw_space": metadata.get("hnsw:space") or "unset",
                }},
            )
        elif problem.startswith("collection was built with model"):
            log.warning(
                "collection was built with a different model, re-run "
                "`python -m ingestion --index`",
                extra={"event": "service_collection_model_mismatch", "extra_data": {
                    "collection": SETTINGS.collection_name,
                    "built_with": metadata.get("embedding_model"),
                    "embedding_model": SETTINGS.model_name,
                }},
            )
        elif problem.startswith("collection was built with embed_dtype"):
            log.warning(
                "collection was built with a different weight dtype, re-run "
                "`python -m ingestion --index`",
                extra={"event": "service_collection_dtype_mismatch", "extra_data": {
                    "collection": SETTINGS.collection_name,
                    "built_with": metadata.get("embed_dtype"),
                    "embed_dtype": SETTINGS.embed_dtype,
                }},
            )
        elif problem.startswith("collection was built with window"):
            log.warning(
                "collection was built with a different token window, re-run "
                "`python -m ingestion --index`",
                extra={"event": "service_collection_window_mismatch", "extra_data": {
                    "collection": SETTINGS.collection_name,
                    "built_with": metadata.get("embed_max_seq_length"),
                    "embed_max_seq_length": SETTINGS.embed_max_seq_length,
                }},
            )


def _open_collection(target_app: FastAPI) -> None:
    """Open the Chroma collection and warn about anything that would make scores meaningless."""
    # Log before touching the DB: on a network share (e.g. \\wsl.localhost from
    # Windows) SQLite can hang silently, and this line marks where it stopped.
    log.info("opening database", extra={"event": "service_database_opening", "extra_data": {"path": SETTINGS.db_path}})
    client = chromadb.PersistentClient(path=SETTINGS.db_path)

    try:
        target_app.state.collection = client.get_collection(
            name=SETTINGS.collection_name
        )
    except chromadb.errors.NotFoundError as exc:
        raise RuntimeError(
            f"ChromaDB collection '{SETTINGS.collection_name}' was not found in "
            f"'{SETTINGS.db_path}'. Check CHROMA_DB_PATH and run "
            "`python -m ingestion --all` first."
        ) from exc

    collection = target_app.state.collection
    health = check_collection(collection)
    log.info(
        "database ready",
        extra={"event": "service_database_ready", "extra_data": {
            "documents": health.documents,
            "collection": SETTINGS.collection_name,
            "path": SETTINGS.db_path,
        }},
    )
    _log_collection_health(collection, health)


def _load_model(target_app: FastAPI) -> None:
    """Create the embedding model and pick up the optional LLM configuration."""
    log.info(
        "loading model",
        extra={"event": "service_model_loading", "extra_data": {
            "model": SETTINGS.model_name,
            "note": "the first download can take a while",
        }},
    )

    # Resolved after the log line so the pause that follows has a cause in the
    # log, and once so the answer is the same everywhere it is reported. The
    # loader is the same one ingestion uses: corpus and queries must agree on
    # device, dtype and window.
    loaded = load_embedding_model(
        SETTINGS.model_name,
        requested_device=SETTINGS.embed_device,
        requested_dtype=SETTINGS.embed_dtype,
        max_seq_length=SETTINGS.embed_max_seq_length,
    )
    target_app.state.model = loaded.model
    target_app.state.model_window = loaded.window
    target_app.state.model_dtype = loaded.dtype
    log.info(
        "model ready",
        extra={"event": "service_model_ready", "extra_data": {
            "model": SETTINGS.model_name,
            "device": loaded.device,
            "dtype": loaded.dtype,
            "max_seq_length": loaded.window[0],
            "max_position_embeddings": loaded.window[1],
        }},
    )
    target_app.state.summarize = GeminiSummary()

    gemini_model = os.getenv("GEMINI_MODEL")
    if not (os.getenv("GEMINI_API_KEY") and gemini_model):
        log.warning(
            "AI summaries disabled, the API returns the journal list only",
            extra={"event": "service_llm_summaries_disabled", "extra_data": {"reason": "GEMINI_API_KEY / GEMINI_MODEL are not set"}},
        )
    else:
        log.info("AI summaries enabled", extra={"event": "service_llm_summaries_enabled", "extra_data": {"gemini_model": gemini_model}})


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.started_at = time.monotonic()
    _log_configuration()
    _open_collection(app)
    _load_model(app)
    yield


app = FastAPI(
    title="Undip Research Semantic Search API",
    description="Semantic search over the harvested Undip eprints2 repository.",
    version=APP_VERSION,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(SETTINGS.cors_allow_origins),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.middleware("http")(request_context)
app.exception_handler(Exception)(unhandled_exception)
app.exception_handler(MediaTypeError)(media_type_error)


# Process-local, per-client-IP limits (see service/ratelimit.py). One window
# for search requests and a smaller one for the Gemini summary call.
_request_limiter = SlidingWindowLimiter(SETTINGS.rate_limit_per_minute)
_llm_limiter = SlidingWindowLimiter(SETTINGS.rate_limit_llm_per_minute)


def _client_ip(request: Request) -> str:
    """Limit key: the socket peer only.

    `X-Forwarded-For` is deliberately ignored: unless a trusted proxy rewrite
    is configured, honouring it would let any client pick a fresh key per
    request and bypass the limit.
    """
    return request.client.host if request.client else "unknown"


@app.get("/health")
def health() -> dict:
    """Liveness probe: is the process up and serving HTTP?

    Deliberately does no database work, so the Compose healthcheck cannot put a
    `COUNT` over 48k rows on a 30-second timer, and a broken index never causes
    a restart loop. Use `/ready` for "can it actually answer searches?".
    """
    return {
        "status": "ok",
        "version": APP_VERSION,
        "uptime_s": _uptime_seconds(app),
    }


@app.get("/ready")
def ready() -> JSONResponse:
    """Readiness probe: is there a usable index behind this process?

    Returns 503 with a `problems` list when the collection is missing, empty,
    not cosine, or built with a different model. `last_ingest` is the summary
    the CLI appended to `data/history.json` for the most recent successful run.
    `oai_sync_failure` separately reports a blocked malformed OAI record; it does
    not make an otherwise usable search index unready. `max_seq_length` and
    `max_position_embeddings` come from `app.state.model_window`, which only
    `_load_model` sets, so code that assigns `app.state.model` directly reports
    nulls there.
    """
    collection = app.state.collection
    health = check_collection(collection)
    if health.cause is not None:
        log.exception(
            "collection unavailable",
            extra={"event": "service_collection_unavailable", "extra_data": {
                "error_type": type(health.cause).__name__,
            }},
            exc_info=health.cause,
        )
    problems = list(health.problems)
    documents = health.documents

    # Successful-run history remains separate from blocked OAI sync state:
    # a malformed source record must alert operators without making a usable
    # search collection fail readiness.
    # the bookkeeping paths are read through `service.bookkeeping`, where the
    # single definition lives; a reload of `main` picks up a new TEMP_DIR.
    last_ingest = _last_ingest(HISTORY_PATH)
    oai_sync_failure = _last_oai_sync_failure(OAI_SYNC_FAILURE_PATH)

    effective, ceiling = getattr(app.state, "model_window", (None, None))
    collection_metadata = getattr(collection, "metadata", None) or {}
    payload = {
        "status": "ok" if not problems else "not_ready",
        "documents": documents,
        "metric": health.metric,
        "model": SETTINGS.model_name,
        "max_seq_length": effective,
        "max_position_embeddings": ceiling,
        # What this process was asked for, next to what the vectors were built
        # with. The `collection_*` pair is null on a collection that predates
        # the keys: unknown, not wrong, so it is reported and not a problem.
        "embed_dtype": SETTINGS.embed_dtype,
        "embed_max_seq_length": SETTINGS.embed_max_seq_length,
        "collection_embed_dtype": collection_metadata.get("embed_dtype"),
        "collection_embed_max_seq_length": collection_metadata.get(
            "embed_max_seq_length"
        ),
        "version": APP_VERSION,
        "uptime_s": _uptime_seconds(app),
        "llm_configured": bool(
            os.getenv("GEMINI_API_KEY") and os.getenv("GEMINI_MODEL")
        ),
        "last_ingest": last_ingest,
        "oai_sync_failure": oai_sync_failure,
        "problems": problems,
    }
    return JSONResponse(status_code=200 if not problems else 503, content=payload)


@app.get("/api/v1/journals")
async def journals(request: Request):
    client_ip = _client_ip(request)
    allowed, retry_after = _request_limiter.check(client_ip)
    if not allowed:
        request_id = getattr(request.state, "request_id", "-")
        log.warning(
            "rate limited",
            extra={"event": "service_rate_limited", "extra_data": {
                "request_id": request_id,
                "client_ip": client_ip,
                "limit": SETTINGS.rate_limit_per_minute,
            }},
        )
        return error_response(
            429,
            "rate_limited",
            "Too Many Requests",
            "Terlalu banyak permintaan. Silakan coba lagi sebentar lagi.",
            None,
            request_id=request_id,
            headers={"Retry-After": str(retry_after)},
        )

    try:
        check_media_types(request)
    except MediaTypeError as exc:
        return exc.response

    params = bind_journals_params(request)
    if isinstance(params, JSONResponse):
        return params

    started = time.perf_counter()

    embedding = await run_in_threadpool(app.state.model.encode, params.q)
    raw = await run_in_threadpool(
        app.state.collection.query,
        query_embeddings=[embedding.tolist()],
        n_results=SETTINGS.n_results,
        include=["metadatas", "distances"],
    )

    metadatas = raw["metadatas"][0] if raw["metadatas"] else []
    distances = raw["distances"][0] if raw["distances"] else []
    results = rank_results(metadatas, distances, params.threshold)

    summary = None
    summary_error = None
    best_score = None
    guidance: list[str] = []

    if not results:
        status = "no_results"
        best_score, guidance = _no_results_hints(params.threshold, distances)
    else:
        llm_allowed, _ = _llm_limiter.check(client_ip)
        if not llm_allowed:
            status = "list_only"
            summary_error = (
                "Batas permintaan ringkasan LLM tercapai. Coba lagi sebentar lagi."
            )
        else:
            try:
                summary = await _summarize(
                    app.state.summarize,
                    params.q,
                    results,
                    SETTINGS.llm_timeout_seconds,
                    SETTINGS.summary_top_k,
                )
                status = "full"
            except SummaryError as exc:
                status = "list_only"
                summary_error = str(exc)

    # Assign the rank globally, then slice for the requested page.
    total = len(results)
    start = (params.number - 1) * params.size
    page = results[start : start + params.size]
    base = str(request.base_url).rstrip("/") + "/api/v1/journals"

    data = []
    try:
        for offset, result in enumerate(page):
            index = start + offset  # position in the whole filtered set
            metadata = metadatas[index] if index < len(metadatas) else {}
            resource_id = journal_id(metadata)
            data.append(
                {
                    "type": "journals",
                    "id": resource_id,
                    "attributes": {
                        "title": result.title,
                        "authors": result.authors,
                        "abstract": result.abstract,
                        "url": result.url,
                        "date": result.date,
                    },
                    "meta": {"rank": result.rank, "score": result.score},
                    "links": {"self": f"{base}/{quote(resource_id, safe='')}"},
                }
            )
    except ValueError:
        request_id = getattr(request.state, "request_id", "-")
        log.error(
            "missing identity",
            extra={"event": "service_missing_identity", "extra_data": {"request_id": request_id}},
        )
        return error_response(
            500,
            "missing_identity",
            "Internal Server Error",
            "Jurnal tanpa identitas tidak dapat ditampilkan.",
            {"pointer": "/data"},
            request_id=request_id,
        )

    log.info(
        "search",
        extra={"event": "service_search_completed", "extra_data": {
            "request_id": getattr(request.state, "request_id", "-"),
            "status": status,
            "count": total,
            "threshold": round(params.threshold, 2),
            "duration_ms": round((time.perf_counter() - started) * 1000),
        }},
    )

    document = {
        "jsonapi": {"version": "1.1"},
        "links": journal_links(base, params, total),
        "meta": {
            "query": params.q,
            "threshold": params.threshold,
            "status": status,
            "summary": summary,
            "summary_error": summary_error,
            "best_score": best_score,
            "guidance": guidance,
            "page": {"size": params.size, "number": params.number, "total": total},
        },
        "data": data,
    }
    validated = schemas.JournalsDocument.model_validate(document)
    return JSONResponse(
        content=validated.model_dump(mode="json"),
        media_type=JSONAPI_MEDIA_TYPE,
    )


app.openapi = lambda: _custom_openapi(app)
