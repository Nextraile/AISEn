"""HTTP API for the Undip semantic search demo.

Conventions in this file:

- Wire format keys are English (`rank`, `score`, `title`, ...); values stay
  Indonesian. Internal names stay English too.
- Anything a student can read (summary, `guidance`, `summary_error`) is written
  in Indonesian. Everything a developer reads (logs, comments) is English.
"""

import json
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

import chromadb
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from common.config import SETTINGS
from common.device import resolve_device
from common.model_window import model_windows
from common.bookkeeping import history_path, sync_failure_path
from service import examples, schemas
from service.jsonapi.protocol import (
    JSONAPI_MEDIA_TYPE,
    JournalParams,
    MediaTypeError,
    _THRESHOLD_DEFAULT as THRESHOLD_DEFAULT,
    _THRESHOLD_MAX as THRESHOLD_MAX,
    _THRESHOLD_MIN as THRESHOLD_MIN,
    bind_journals_params,
    check_media_types,
    error_response,
    journal_id,
    journal_links,
)
from service.search.ratelimit import SlidingWindowLimiter
from service.search.ranking import SearchResult, metadata_text, rank_results
from service.search.readiness import check_collection
from service.search.summaries import (
    GUIDANCE, GeminiSummary, LLMError, SummaryError, build_prompt, log,
    sanitize_citations, summarize_with_llm, _no_results_hints, _summarize,
)

# Threshold bounds are re-exported from `service.jsonapi`, where
# `JournalParams` captures them; tests read them from here.
APP_VERSION = "0.3.0"

_REQUEST_ID_VALID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Security response headers, sent on every response. Swagger UI and ReDoc
# pages cannot run under the strict CSP (they load scripts and styles from
# the CDN and inject inline data), so their own paths get a relaxed policy.
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}
_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
    "base-uri 'self'; form-action 'self'"
)
_DOCS_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "img-src 'self' data: https://fastapi.tiangolo.com; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)
_DOCS_PATHS = frozenset({"/docs", "/redoc", "/openapi.json"})

# Run bookkeeping lives under `TEMP_DIR`, beside the pipeline artifacts. The
# serving image ships no `ingestion/` package, so `ingestion/paths.py` cannot be
# imported here; the names live in `common/bookkeeping.py`, which both images
# copy, and `ingestion/paths.py` delegates to it, so there is one definition,
# not two that have to agree. The `api` service bind-mounts all of `../data`, so
# its `TEMP_DIR` and the CLI's resolve to the same directory.
BOOKKEEPING_DIR = Path(SETTINGS.temp_dir)
HISTORY_PATH = history_path(BOOKKEEPING_DIR)
OAI_SYNC_FAILURE_PATH = sync_failure_path(BOOKKEEPING_DIR)


def _last_ingest() -> dict | None:
    """The most recent successful ingestion run, or None if none is recorded.

    `data/history.json` is append-only JSONL (one entry per successful run), so
    the answer is the last parseable line. The container mounts `./data`, so
    this is the same file `ingestion/reporting.py` wrote on the host. A missing
    file just means "no ingest recorded yet", and a torn final line from an
    interrupted append is skipped rather than reported as data.
    """
    try:
        lines = HISTORY_PATH.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            return json.loads(line)
        except ValueError:
            continue
    return None


def _last_oai_sync_failure() -> dict | None:
    """The latest blocked OAI record, if a sync is waiting for operator action.

    This sidecar is separate from successful-run history: a blocked sync does
    not make the search index unready, but it must be visible to the watcher.
    """
    try:
        failure = json.loads(
            OAI_SYNC_FAILURE_PATH.read_text(encoding="utf-8")
        )
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        log.warning(
            "OAI sync failure marker unreadable",
            extra={"event": "service_oai_sync_failure_marker_unreadable", "extra_data": {
                "error_type": type(error).__name__,
            }},
        )
        return {
            "status": "unknown",
            "kind": "oai_record",
            "error": "Could not read OAI sync failure marker",
        }
    return failure if isinstance(failure, dict) else {
        "status": "unknown",
        "kind": "oai_record",
        "error": "OAI sync failure marker is not a JSON object",
    }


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
                    "fix": "python -m ingestion.ingest --all (or the tools profile)",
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
                "`python -m ingestion.ingest --index`",
                extra={"event": "service_collection_model_mismatch", "extra_data": {
                    "collection": SETTINGS.collection_name,
                    "built_with": metadata.get("embedding_model"),
                    "embedding_model": SETTINGS.model_name,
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
            "`python -m ingestion.ingest --all` first."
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

    # Imported here so tests that inject a fake model never pay for the torch
    # import, and so uvicorn logs the DB check above before the slow step.
    from sentence_transformers import SentenceTransformer

    # Resolved after the log line so the pause that follows has a cause in the
    # log, and once so the answer is the same everywhere it is reported.
    device = resolve_device(SETTINGS.embed_device)
    target_app.state.model = SentenceTransformer(SETTINGS.model_name, device=device)
    target_app.state.model_window = model_windows(target_app.state.model)
    log.info(
        "model ready",
        extra={"event": "service_model_ready", "extra_data": {
            "model": SETTINGS.model_name,
            "device": device,
            "max_seq_length": target_app.state.model_window[0],
            "max_position_embeddings": target_app.state.model_window[1],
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


@app.middleware("http")
async def request_context(request: Request, call_next):
    """Tag every request with an id and log one line per completed request.

    The id is echoed back in `X-Request-ID` and appears in the 500 body, so a
    user can quote one string that ties their report to this log.
    """
    request_id = request.headers.get("X-Request-ID")
    if not request_id or not _REQUEST_ID_VALID.match(request_id):
        request_id = uuid.uuid4().hex[:12]
    request.state.request_id = request_id
    started = time.perf_counter()

    try:
        response = await call_next(request)
    except Exception:  # noqa: BLE001 - logged with the id, re-raised to the handle
        log.exception(
            "request failed",
            extra={"event": "service_request_failed", "extra_data": {
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
            }},
        )
        raise

    duration_ms = (time.perf_counter() - started) * 1000
    response.headers["X-Request-ID"] = request_id
    for name, value in _SECURITY_HEADERS.items():
        response.headers[name] = value
    response.headers["Content-Security-Policy"] = (
        _DOCS_CONTENT_SECURITY_POLICY
        if request.url.path in _DOCS_PATHS
        else _CONTENT_SECURITY_POLICY
    )
    log.info(
        "request",
        extra={"event": "service_request_completed", "extra_data": {
            "request_id": request_id,
            "method": request.method,
            "path": request.url.path,
            "status": response.status_code,
            "duration_ms": round(duration_ms),
        }},
    )
    return response


@app.exception_handler(Exception)
async def unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
    """Turn an unexpected error into a JSON:API 500 that carries the request id."""
    request_id = getattr(request.state, "request_id", "-")
    log.exception(
        "unhandled error",
        extra={"event": "service_unhandled_error", "extra_data": {"request_id": request_id}},
        exc_info=exc,
    )
    return error_response(
        status=500,
        code="internal_error",
        title="Internal Server Error",
        detail="Terjadi kesalahan internal. Coba lagi.",
        source={"pointer": ""},
        request_id=request_id,
    )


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
    last_ingest = _last_ingest()
    oai_sync_failure = _last_oai_sync_failure()

    effective, ceiling = getattr(app.state, "model_window", (None, None))
    payload = {
        "status": "ok" if not problems else "not_ready",
        "documents": documents,
        "metric": health.metric,
        "model": SETTINGS.model_name,
        "max_seq_length": effective,
        "max_position_embeddings": ceiling,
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


@app.exception_handler(MediaTypeError)
async def media_type_error(request: Request, exc: MediaTypeError) -> JSONResponse:
    """Render a `MediaTypeError` raised outside the route body (dependencies).

    The route catches this itself for the media-type checks, but a dependency
    runs before that `try`, so a bad query parameter would otherwise fall
    through to the catch-all 500 handler.
    """
    return exc.response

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


def _custom_openapi() -> dict:
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    components = schema.setdefault("components", {}).setdefault("schemas", {})
    for name, model in vars(schemas).items():
        if not isinstance(model, type) or not hasattr(model, "model_fields"):
            continue
        if model.__module__ != schemas.__name__:
            continue
        model_schema = model.model_json_schema(
            ref_template="#/components/schemas/{model}"
        )
        for def_name, def_schema in model_schema.pop("$defs", {}).items():
            components.setdefault(def_name, def_schema)
        components[name] = model_schema

    journal_get = schema["paths"]["/api/v1/journals"]["get"]
    param_properties = JournalParams.model_json_schema()["properties"]
    parameters = []
    for field_name, field in JournalParams.model_fields.items():
        property_schema = {
            key: value
            for key, value in param_properties[field.alias].items()
            if key not in ("title", "description")
        }
        parameters.append(
            {
                "name": field.alias,
                "in": "query",
                "required": field.is_required(),
                "description": field.description,
                "schema": property_schema,
            }
        )
    journal_get["parameters"] = parameters

    vendor = "application/vnd.api+json"
    journal_get["responses"]["200"] = {
        "description": "The filtered journals collection, sliced to the requested page.",
        "content": {
            vendor: {
                "schema": {"$ref": "#/components/schemas/JournalsDocument"},
                "examples": {
                    "full_page": {
                        "summary": "One resource on page 2 with an AI summary.",
                        "value": examples.JOURNALS_200,
                    }
                },
            }
        },
    }
    for status, block in examples.JOURNAL_ERRORS.items():
        journal_get["responses"][status] = {
            "description": block["description"],
            "content": {
                vendor: {
                    "schema": {"$ref": "#/components/schemas/JSONAPIErrorResponse"},
                    "examples": block["examples"],
                }
            },
        }

    ready_get = schema["paths"]["/ready"]["get"]
    ready_get["responses"]["200"] = {
        "description": "Service is ready and the collection is usable.",
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/ReadyResponse"},
                "examples": {
                    "ready": {
                        "summary": "Collection usable; empty problems list.",
                        "value": examples.READY_200,
                    }
                },
            }
        },
    }
    ready_get["responses"].setdefault("503", {"description": "Service not ready"})
    ready_get["responses"]["503"]["content"] = {
        "application/json": {
            "schema": {"$ref": "#/components/schemas/ReadyResponse"},
            "examples": {
                "not_ready": {
                    "summary": "Collection empty; problems populated.",
                    "value": examples.READY_503,
                }
            },
        }
    }

    health_get = schema["paths"]["/health"]["get"]
    health_get["responses"]["200"] = {
        "description": "Service is alive.",
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/HealthResponse"},
                "examples": {
                    "alive": {
                        "summary": "Process up and serving HTTP.",
                        "value": examples.HEALTH_200,
                    }
                },
            }
        },
    }

    app.openapi_schema = schema
    return schema


app.openapi = _custom_openapi

