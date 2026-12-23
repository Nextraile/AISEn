"""Environment-backed configuration shared by the API and the ingestion script.

Every value defaults to what used to be hardcoded in `service/main.py` / `ingestion/cli/main.py`, so
an empty environment reproduces the previous behaviour exactly. The module is
read once at import (`SETTINGS`), which is what keeps the API and `ingestion/cli/main.py`
from disagreeing about the model, the database path, or the threshold.

Nothing here reads a file: the environment is `os.environ`. `backend/.env` is
loaded by whoever starts the process -- `uvicorn ... --env-file .env`, Docker
Compose's `env_file`, and `python -m ingestion` (whose entry point reads the
file before importing the CLI). Every variable is listed in `.env.example`.

`GEMINI_API_KEY` / `GEMINI_MODEL` are deliberately absent: they are optional and
read per call, so tests can add and remove them.
"""

from __future__ import annotations

import os
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from dataclasses import dataclass
from typing import Mapping

DEFAULT_EMBEDDING_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DEFAULT_EMBED_DEVICE = "auto"
DEFAULT_EMBED_DTYPE = "auto"
DEFAULT_DB_PATH = "./data/vector_db"
DEFAULT_COLLECTION = "undip_eprints2"
DEFAULT_N_RESULTS = 100
DEFAULT_SUMMARY_TOP_K = 5
DEFAULT_LLM_TIMEOUT_SECONDS = 15.0
DEFAULT_LOG_LEVEL = "INFO"
DEFAULT_LOG_FORMAT = "text"
# TZ is the IANA zone for the local clock: it sets the offset on common.log and
# service/watch.py timestamps and drives the Ofelia cron schedule. Empty leaves
# the host's local zone unchanged; Compose supplies Asia/Jakarta (WIB).
DEFAULT_TIMEZONE = ""
DEFAULT_LOG_FILE = ""
DEFAULT_THRESHOLD_MIN = 0.1
DEFAULT_THRESHOLD_MAX = 0.9
DEFAULT_THRESHOLD_DEFAULT = 0.60
DEFAULT_CORS_ALLOW_ORIGINS = ()
# Per-client-IP limits on GET /api/v1/journals. `<= 0` disables the limit.
DEFAULT_RATE_LIMIT_PER_MINUTE = 60
# Separate, smaller budget for the Gemini summary call; exceeding it returns
# `list_only` instead of failing the request.
DEFAULT_RATE_LIMIT_LLM_PER_MINUTE = 10

DEFAULT_OAI_ENDPOINT = "https://eprints2.undip.ac.id/cgi/oai2"
DEFAULT_OAI_REQUEST_TIMEOUT_SECONDS = 60
DEFAULT_INGEST_TARGET = 1000
DEFAULT_INGEST_JSON_PATH = "data/documents.json"
DEFAULT_INSERT_BATCH_SIZE = 1000
DEFAULT_EMBED_BATCH_SIZE = 64
# 0 keeps the model's own max_seq_length; a positive value overrides it for
# both ingestion and the service, so corpus and queries share one window.
DEFAULT_EMBED_MAX_SEQ_LENGTH = 0
DEFAULT_MIN_DESCRIPTION_CHARS = 50

# Everything a resumed run needs that is not the final output lives here:
# harvest cursor, in-flight index state, and the single-writer lock. The
# directory is disposable by definition, so deleting it only costs rework.
DEFAULT_TEMP_DIR = "data/temp"

# Minimum wall-clock seconds between progress lines for long-running loops.
DEFAULT_PROGRESS_INTERVAL_SECONDS = 5
DEFAULT_EMBED_CHUNK_SIZE = 5000

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
LOG_FORMATS = ("text", "json")

# `auto` means "use CUDA when this torch build can see a GPU". `cuda` is a
# promise: it fails at load time instead of quietly running on the CPU, because
# a silent fallback turns a three-minute encode into a forty-minute one.
EMBED_DEVICES = ("auto", "cpu", "cuda")
EMBED_DTYPES = ("auto", "float32", "float16", "bfloat16")

# ChromaDB rejects a single insert above roughly 5,461 records.
CHROMA_MAX_BATCH = 5461


def _text(env: Mapping[str, str], name: str, default: str) -> str:
    """Read a string, treating an empty value as 'not set'."""
    value = env.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def _number(env: Mapping[str, str], name: str, default, cast):
    """Read a number, naming the variable when it cannot be parsed."""
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return cast(raw)
    except (TypeError, ValueError):
        raise ValueError(
            f"{name}={raw!r} is not a valid {cast.__name__}."
        ) from None


def _csv(env: Mapping[str, str], name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """Read a comma-separated list; an empty value keeps the default."""
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    items = tuple(part.strip() for part in raw.split(",") if part.strip())
    if not items:
        raise ValueError(f"{name}={raw!r} must contain at least one value.")
    return items


def _normalise_device(value: str) -> str:
    """`cuda:0` and `cuda:1` are the same setting as `cuda` to this code.

    The device index is not used: one model is loaded, on whichever device the
    caller resolved. Normalising here keeps the stored value identical to what
    `compare` and the collection metadata carry.
    """
    lowered = value.strip().lower()
    if lowered.split(":")[0] == "cuda":
        return "cuda"
    return lowered


@dataclass(frozen=True)
class Settings:
    """Runtime configuration. Build with `Settings.from_env()`, not directly."""

    model_name: str = DEFAULT_EMBEDDING_MODEL
    embed_device: str = DEFAULT_EMBED_DEVICE
    embed_max_seq_length: int = DEFAULT_EMBED_MAX_SEQ_LENGTH
    embed_dtype: str = DEFAULT_EMBED_DTYPE
    db_path: str = DEFAULT_DB_PATH
    collection_name: str = DEFAULT_COLLECTION
    n_results: int = DEFAULT_N_RESULTS
    summary_top_k: int = DEFAULT_SUMMARY_TOP_K
    llm_timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS
    log_level: str = DEFAULT_LOG_LEVEL
    log_format: str = DEFAULT_LOG_FORMAT
    log_file: str = DEFAULT_LOG_FILE
    timezone: str = DEFAULT_TIMEZONE
    threshold_min: float = DEFAULT_THRESHOLD_MIN
    threshold_max: float = DEFAULT_THRESHOLD_MAX
    threshold_default: float = DEFAULT_THRESHOLD_DEFAULT
    cors_allow_origins: tuple[str, ...] = DEFAULT_CORS_ALLOW_ORIGINS
    rate_limit_per_minute: int = DEFAULT_RATE_LIMIT_PER_MINUTE
    rate_limit_llm_per_minute: int = DEFAULT_RATE_LIMIT_LLM_PER_MINUTE

    oai_endpoint: str = DEFAULT_OAI_ENDPOINT
    oai_request_timeout_seconds: int = DEFAULT_OAI_REQUEST_TIMEOUT_SECONDS
    ingest_target: int = DEFAULT_INGEST_TARGET
    ingest_json_path: str = DEFAULT_INGEST_JSON_PATH
    insert_batch_size: int = DEFAULT_INSERT_BATCH_SIZE
    embed_batch_size: int = DEFAULT_EMBED_BATCH_SIZE
    embed_chunk_size: int = DEFAULT_EMBED_CHUNK_SIZE
    progress_interval_seconds: int = DEFAULT_PROGRESS_INTERVAL_SECONDS
    min_description_chars: int = DEFAULT_MIN_DESCRIPTION_CHARS
    temp_dir: str = DEFAULT_TEMP_DIR

    def validate(self) -> "Settings":
        """Fail fast on combinations the service cannot honour.

        Called by `from_env()`, so a bad `.env` stops startup with a message
        naming the variable, instead of surfacing later as a 422 or as a
        threshold that silently filters everything out.

        Returns `self` so `from_env()` can validate while constructing.
        """
        problems: list[str] = []

        if not (0.0 <= self.threshold_min < self.threshold_max <= 1.0):
            problems.append(
                "THRESHOLD_MIN/THRESHOLD_MAX must satisfy 0 <= min < max <= 1 "
                f"(got {self.threshold_min} and {self.threshold_max})."
            )
        if not (self.threshold_min < self.threshold_default < self.threshold_max):
            problems.append(
                "THRESHOLD_DEFAULT must lie between THRESHOLD_MIN and "
                f"THRESHOLD_MAX (got {self.threshold_default})."
            )
        if self.n_results < 1:
            problems.append("SEARCH_N_RESULTS must be >= 1.")
        if self.summary_top_k < 1 or self.summary_top_k > self.n_results:
            problems.append(
                "SUMMARY_TOP_K must be >= 1 and <= SEARCH_N_RESULTS "
                f"(got {self.summary_top_k})."
            )
        if self.llm_timeout_seconds <= 0:
            problems.append("LLM_TIMEOUT_SECONDS must be > 0.")
        if self.log_level not in LOG_LEVELS:
            problems.append(
                f"LOG_LEVEL must be one of {', '.join(LOG_LEVELS)}."
            )
        if self.log_format not in LOG_FORMATS:
            problems.append(
                f"LOG_FORMAT must be one of {', '.join(LOG_FORMATS)}."
            )
        if self.embed_max_seq_length < 0:
            problems.append(
                "EMBED_MAX_SEQ_LENGTH must be >= 0 "
                f"(got {self.embed_max_seq_length})."
            )
        if self.embed_dtype not in EMBED_DTYPES:
            problems.append(
                f"EMBED_DTYPE must be one of {', '.join(EMBED_DTYPES)} "
                f"(got {self.embed_dtype!r})."
            )
        if self.embed_device not in EMBED_DEVICES:
            problems.append(
                f"EMBED_DEVICE must be one of {', '.join(EMBED_DEVICES)} "
                f"(got {self.embed_device!r})."
            )
        if self.progress_interval_seconds < 1:
            problems.append("PROGRESS_INTERVAL_SECONDS must be >= 1 second.")
        if self.embed_chunk_size < 1:
            problems.append("EMBED_CHUNK_SIZE must be >= 1.")
        if not 1 <= self.insert_batch_size <= CHROMA_MAX_BATCH:
            problems.append(
                f"INSERT_BATCH_SIZE must be 1..{CHROMA_MAX_BATCH} (ChromaDB limit)."
            )
        if self.embed_batch_size < 1:
            problems.append("EMBED_BATCH_SIZE must be >= 1.")
        if self.ingest_target < 1:
            problems.append("INGEST_TARGET must be >= 1.")
        if self.oai_request_timeout_seconds < 1:
            problems.append("OAI_REQUEST_TIMEOUT_SECONDS must be >= 1 second.")
        if self.min_description_chars < 0:
            problems.append("MIN_DESCRIPTION_CHARS cannot be negative.")
        if not self.temp_dir.strip():
            problems.append("TEMP_DIR cannot be empty.")
        # Empty is allowed and means "use the machine's zone". A non-empty value
        # has to name a zone: a typo must fail loudly rather than silently logging
        # the wrong offset.
        if self.timezone:
            try:
                ZoneInfo(self.timezone)
            except (ZoneInfoNotFoundError, ValueError):
                problems.append(
                    f"TZ must be an IANA zone name like Asia/Jakarta, got {self.timezone!r}."
                )

        if problems:
            raise ValueError("Invalid configuration:\n- " + "\n- ".join(problems))
        return self

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        """Build settings from a mapping (defaults to `os.environ`)."""
        source = os.environ if env is None else env
        return cls(
            model_name=_text(source, "EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL),
            embed_device=_normalise_device(
                _text(source, "EMBED_DEVICE", DEFAULT_EMBED_DEVICE)
            ),
            embed_max_seq_length=_number(
                source, "EMBED_MAX_SEQ_LENGTH", DEFAULT_EMBED_MAX_SEQ_LENGTH, int
            ),
            embed_dtype=_text(source, "EMBED_DTYPE", DEFAULT_EMBED_DTYPE).lower(),
            db_path=_text(source, "CHROMA_DB_PATH", DEFAULT_DB_PATH),
            collection_name=_text(source, "CHROMA_COLLECTION", DEFAULT_COLLECTION),
            n_results=_number(source, "SEARCH_N_RESULTS", DEFAULT_N_RESULTS, int),
            summary_top_k=_number(source, "SUMMARY_TOP_K", DEFAULT_SUMMARY_TOP_K, int),
            llm_timeout_seconds=_number(
                source, "LLM_TIMEOUT_SECONDS", DEFAULT_LLM_TIMEOUT_SECONDS, float
            ),
            log_level=_text(source, "LOG_LEVEL", DEFAULT_LOG_LEVEL).upper(),
            log_format=_text(source, "LOG_FORMAT", DEFAULT_LOG_FORMAT).lower(),
            log_file=_text(source, "LOG_FILE", DEFAULT_LOG_FILE),
            timezone=_text(source, "TZ", DEFAULT_TIMEZONE),
            threshold_min=_number(source, "THRESHOLD_MIN", DEFAULT_THRESHOLD_MIN, float),
            threshold_max=_number(source, "THRESHOLD_MAX", DEFAULT_THRESHOLD_MAX, float),
            threshold_default=_number(
                source, "THRESHOLD_DEFAULT", DEFAULT_THRESHOLD_DEFAULT, float
            ),
            cors_allow_origins=_csv(
                source, "CORS_ALLOW_ORIGINS", DEFAULT_CORS_ALLOW_ORIGINS
            ),
            rate_limit_per_minute=_number(
                source, "RATE_LIMIT_PER_MINUTE", DEFAULT_RATE_LIMIT_PER_MINUTE, int
            ),
            rate_limit_llm_per_minute=_number(
                source, "RATE_LIMIT_LLM_PER_MINUTE",
                DEFAULT_RATE_LIMIT_LLM_PER_MINUTE, int
            ),
            oai_endpoint=_text(source, "OAI_ENDPOINT", DEFAULT_OAI_ENDPOINT),
            oai_request_timeout_seconds=_number(
                source, "OAI_REQUEST_TIMEOUT_SECONDS",
                DEFAULT_OAI_REQUEST_TIMEOUT_SECONDS, int
            ),
            ingest_target=_number(source, "INGEST_TARGET", DEFAULT_INGEST_TARGET, int),
            ingest_json_path=_text(
                source, "INGEST_JSON_PATH", DEFAULT_INGEST_JSON_PATH
            ),
            insert_batch_size=_number(
                source, "INSERT_BATCH_SIZE", DEFAULT_INSERT_BATCH_SIZE, int
            ),
            embed_batch_size=_number(
                source, "EMBED_BATCH_SIZE", DEFAULT_EMBED_BATCH_SIZE, int
            ),
            embed_chunk_size=_number(
                source, "EMBED_CHUNK_SIZE", DEFAULT_EMBED_CHUNK_SIZE, int
            ),
            progress_interval_seconds=_number(
                source, "PROGRESS_INTERVAL_SECONDS", DEFAULT_PROGRESS_INTERVAL_SECONDS, int
            ),
            min_description_chars=_number(
                source, "MIN_DESCRIPTION_CHARS", DEFAULT_MIN_DESCRIPTION_CHARS, int
            ),
            temp_dir=_text(source, "TEMP_DIR", DEFAULT_TEMP_DIR),
        ).validate()


SETTINGS = Settings.from_env()
