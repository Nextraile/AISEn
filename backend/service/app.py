"""HTTP API for the Undip semantic search demo.

Conventions in this file:

- Wire format is Indonesian (`peringkat`, `skor`, `judul`, ...) because the
  frontend reads those exact keys; internal names stay English.
- Anything a student can read (summary, `arahan`, `ringkasan_error`) is written
  in Indonesian. Everything a developer reads (logs, comments) is English.
"""

import asyncio
import json
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import chromadb
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from common.log import configure_logging
from common.config import SETTINGS
from common.device import resolve_device
from common.model_window import model_windows
from common.bookkeeping import history_path, sync_failure_path
from service.ranking import SearchResponse, SearchResult, metadata_text, rank_results

# Threshold bounds are captured by `SearchRequest` when the class is created,
# so they must be module-level names rather than read from `SETTINGS` inline.
THRESHOLD_MIN = SETTINGS.threshold_min
THRESHOLD_MAX = SETTINGS.threshold_max
THRESHOLD_DEFAULT = SETTINGS.threshold_default

APP_VERSION = "0.3.0"

GUIDANCE = [
    "Coba kalimat yang lebih spesifik.",
    "Perluas topik pencarian.",
]

log = configure_logging("aisen.search")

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
        return {
            "status": "unknown",
            "kind": "oai_record",
            "error": f"Could not read OAI sync failure marker: {error}",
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
    total_documents = collection.count()
    log.info(
        "database ready",
        extra={"event": "service_database_ready", "extra_data": {
            "documents": total_documents,
            "collection": SETTINGS.collection_name,
            "path": SETTINGS.db_path,
        }},
    )
    if total_documents == 0:
        log.warning(
            "collection is EMPTY, every search will return no_results even "
            "though the startup checks pass",
            extra={"event": "service_collection_empty", "extra_data": {
                "collection": SETTINGS.collection_name,
                "fix": "python -m ingestion.ingest --all (or the tools profile)",
            }},
        )

    metadata = collection.metadata or {}
    if metadata.get("hnsw:space") != "cosine":
        log.warning(
            "collection does not use cosine space, similarity scores are meaningless",
            extra={"event": "service_collection_metric_mismatch", "extra_data": {
                "collection": SETTINGS.collection_name,
                "hnsw_space": metadata.get("hnsw:space") or "unset",
            }},
        )

    # Stored vectors and query vectors must come from the same model. Changing
    # EMBEDDING_MODEL without re-indexing still returns results, but the
    # scores are computed in two different spaces.
    recorded_model = metadata.get("embedding_model")
    if recorded_model and recorded_model != SETTINGS.model_name:
        log.warning(
            "collection was built with a different model, re-run "
            "`python -m ingestion.ingest --index`",
            extra={"event": "service_collection_model_mismatch", "extra_data": {
                "collection": SETTINGS.collection_name,
                "built_with": recorded_model,
                "embedding_model": SETTINGS.model_name,
            }},
        )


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
    target_app.state.summarize = summarize_with_llm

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


@app.middleware("http")
async def request_context(request: Request, call_next):
    """Tag every request with an id and log one line per completed request.

    The id is echoed back in `X-Request-ID` and appears in the 500 body, so a
    user can quote one string that ties their report to this log.
    """
    request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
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
    """Turn an unexpected error into a JSON 500 that carries the request id."""
    request_id = getattr(request.state, "request_id", "-")
    log.exception(
        "unhandled error",
        extra={"event": "service_unhandled_error", "extra_data": {"request_id": request_id}},
        exc_info=exc,
    )
    return JSONResponse(
        status_code=500,
        content={
            "detail": "Terjadi kesalahan internal. Coba lagi.",
            "request_id": request_id,
        },
        headers={"X-Request-ID": request_id},
    )


class SearchRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    query: str = Field(
        ..., min_length=1, description="Free-text search query (Indonesian or English)."
    )
    threshold: float = Field(
        default=THRESHOLD_DEFAULT,
        validation_alias=AliasChoices("threshold", "max_threshold"),
        ge=THRESHOLD_MIN,
        le=THRESHOLD_MAX,
        description=(
            "Minimum similarity (1 - cosine distance). Higher = stricter. "
            "`max_threshold` is accepted as a deprecated alias."
        ),
    )


class LLMError(Exception):
    """The message is shown to users, so write it in Indonesian."""


class SummaryError(Exception):
    """Internal signal: the summary step failed, mapped to `ringkasan_error`."""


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
    sources = "\n\n".join(f"[{r.peringkat}] {r.judul}\n{r.deskripsi}" for r in results)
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
    return sanitize_citations(text, {r.peringkat for r in results})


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
    problems: list[str] = []
    documents = 0
    metadata: dict = {}

    try:
        collection = app.state.collection
        documents = collection.count()
        metadata = collection.metadata or {}
    except Exception as exc:  # noqa: BLE001 - readiness must report, not raise
        problems.append(f"collection unavailable: {exc}")

    if not problems:
        if documents == 0:
            problems.append(
                "collection is empty: run `python -m ingestion.ingest --all` (or the tools "
                "profile) before serving searches"
            )
        if metadata.get("hnsw:space") != "cosine":
            problems.append(
                "collection does not use hnsw:space=cosine: similarity scores "
                "are meaningless"
            )
        recorded_model = metadata.get("embedding_model")
        if recorded_model and recorded_model != SETTINGS.model_name:
            problems.append(
                f"collection was built with model '{recorded_model}' but "
                f"EMBEDDING_MODEL is '{SETTINGS.model_name}': re-run 'python -m ingestion.ingest --index'"
            )

    # Successful-run history remains separate from blocked OAI sync state:
    # a malformed source record must alert operators without making a usable
    # search collection fail readiness.
    last_ingest = _last_ingest()
    oai_sync_failure = _last_oai_sync_failure()

    effective, ceiling = getattr(app.state, "model_window", (None, None))
    payload = {
        "status": "ok" if not problems else "not_ready",
        "documents": documents,
        "metric": metadata.get("hnsw:space"),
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


async def _summarize(query: str, results: list[SearchResult]) -> str:
    """Run the summary step with a timeout, translating failures for the user."""
    try:
        return await asyncio.wait_for(
            run_in_threadpool(
                app.state.summarize, query, results[: SETTINGS.summary_top_k]
            ),
            timeout=SETTINGS.llm_timeout_seconds,
        )
    except asyncio.TimeoutError:
        log.warning(
            "LLM timed out",
            extra={"event": "service_llm_timeout", "extra_data": {"timeout": "{}s".format(SETTINGS.llm_timeout_seconds)}},
        )
        raise SummaryError("LLM tidak merespons tepat waktu. Coba lagi.") from None
    except LLMError as exc:
        log.warning("LLM failed", extra={"event": "service_llm_failed", "extra_data": {"reason": str(exc)}})
        raise SummaryError(str(exc)) from exc
    except Exception:
        log.exception("LLM failed", extra={"event": "service_llm_unexpected_failure", "extra_data": {"reason": "unexpected error"}})
        raise SummaryError("Ringkasan gagal dibuat. Coba lagi.") from None


@app.post("/search", response_model=SearchResponse)
async def search(payload: SearchRequest, request: Request) -> SearchResponse:
    started = time.perf_counter()

    embedding = await run_in_threadpool(app.state.model.encode, payload.query)
    raw = await run_in_threadpool(
        app.state.collection.query,
        query_embeddings=[embedding.tolist()],
        n_results=SETTINGS.n_results,
        include=["metadatas", "distances"],
    )

    metadatas = raw["metadatas"][0] if raw["metadatas"] else []
    distances = raw["distances"][0] if raw["distances"] else []
    results = rank_results(metadatas, distances, payload.threshold)

    ringkasan = None
    ringkasan_error = None
    skor_tertinggi = None
    arahan: list[str] = []

    if not results:
        status = "no_results"
        skor_tertinggi, arahan = _no_results_hints(payload.threshold, distances)
    else:
        try:
            ringkasan = await _summarize(payload.query, results)
            status = "full"
        except SummaryError as exc:
            status = "list_only"
            ringkasan_error = str(exc)

    log.info(
        "search",
        extra={"event": "service_search_completed", "extra_data": {
            "request_id": getattr(request.state, "request_id", "-"),
            "status": status,
            "count": len(results),
            "threshold": round(payload.threshold, 2),
            "duration_ms": round((time.perf_counter() - started) * 1000),
        }},
    )

    return SearchResponse(
        query=payload.query,
        threshold=payload.threshold,
        count=len(results),
        results=results,
        status=status,
        ringkasan=ringkasan,
        ringkasan_error=ringkasan_error,
        skor_tertinggi=skor_tertinggi,
        arahan=arahan,
    )
