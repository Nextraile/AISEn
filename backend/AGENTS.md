# AGENTS.md

## What this repo is

One small service: FastAPI semantic search over harvested Universitas Diponegoro (Undip) eprints2. Modules are grouped by role (`common/`, `service/`, `ingestion/`, `docker/`) with top-level imports, no lockfile; the CI command and test toolchain are in [docs/TESTING.md](docs/TESTING.md#running-suite). Tests live in `tests/` (pytest, fake model/collection, no model download). Python 3.11.

Long-form maintainer docs live in `docs/`: the index is `docs/README.md`; module map and seams are `docs/ARCHITECTURE.md`; the test layout and fakes are `docs/TESTING.md`; how to change a stage or the API is `docs/CONTRIBUTING.md`; the wire contract is `docs/API.md`; the pipeline and storage contract is `docs/DATA.md`.

- `service/main.py` — the service (also what the Dockerfile serves: `CMD uvicorn service.main:app`): async endpoint, embedding/query offloaded via `run_in_threadpool`, explicit `RuntimeError` at startup when the Chroma collection is missing, Gemini summary with citations and fallback to list-only. Adds a request-id middleware (`service/middleware.py`) and a catch-all 500 handler.
- `service/jsonapi/` — the JSON:API protocol for the journals collection: error envelope (`errors.py`), media-type negotiation (`415`/`406`, `media.py`), query-parameter binding (`filter[...]`, `page[...]`, `params.py`), resource id and page links (`resources.py`). Routes in `service/main.py` call it; the package imports nothing from `service.main`.
- `service/search/readiness.py` — `check_collection()` returns collection health (documents, metric, problems), the one set of health rules used by both the startup check in `service/main.py` and the `/ready` probe, so the rules are stated once.
- `common/config.py` — the single source of configuration; `GEMINI_API_KEY` / `GEMINI_MODEL` are intentionally *not* part of it (optional, read per call so tests can set and clear them). [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#settings)
- `common/device.py` — `resolve_device()` turns `EMBED_DEVICE` (`auto` / `cpu` / `cuda`, and `cuda:<n>` normalized to `cuda`) into the concrete device the model loads on. `auto` prefers CUDA when torch can see a GPU; `cuda` raises instead of falling back, so a CPU-only torch build fails loudly rather than turning a short encode into a long one. `resolve_dtype()` and `concrete_dtype_name()` do the same for `EMBED_DTYPE` (`auto` = float16 on CUDA, float32 on CPU), and `DTYPES` aliases `common.config.EMBED_DTYPES` so the table is stated once. The resolved device and dtype are logged and written to `history.json`. GPU/CPU serving and build details: [README.md](README.md#gpu).
- `common/model_loader.py` — the one place the embedding model is constructed (`load_embedding_model`, returning `LoadedModel(model, device, dtype, window)`), so ingestion and the API cannot disagree about device, dtype or truncation window. `probe_window` is the torch-free companion the normalize stage uses.
- `common/model_window.py` — the single source of the effective-window/ceiling pair (`max_seq_length`, `max_position_embeddings`). Imports no torch and never raises; used by both model-loading paths in `ingestion/index/`, `service/main.py`'s `_load_model`, and `/ready`.
- `common/log.py` — shared structured text/JSON logging. Every line has a local millisecond timestamp with an explicit UTC offset (WIB `+07:00` under the Compose default), severity, logger, and event token. Text renders it as `YYYY-MM-DD HH:MM:SS.mmm +07:00`; JSON keeps strict ISO-8601. JSON uses a stable `{timestamp, severity, logger, event, data}` envelope; text carries the same fields and flattens nested data with dot-separated names. Strings use JSON escaping; numbers and booleans stay typed; `PathLike` values serialize as paths and unknown objects fail explicitly. **Progress cadence and fields:** long-running loops emit recurring wall-clock progress (5 seconds by default), including after accepted, rejected, deleted, duplicate, and unchanged records. When total work is known, use `stage`, `done`, `total`, `percent`, `rate_per_s`, and `eta_s`; when unknown, set `total`, `percent`, and `eta_s` to null while continuing to report known counts. Resume lines use the same fields and show reused work with `done`, `total`, and `reused`. Put measurements in structured `extra_data`. Stage/run timing fields: [README.md](README.md#observability). The file handler is best-effort: a `LOG_FILE` that cannot be opened is reported as a `logging_file_unavailable` warning on the stream and the run carries on with stream logging only.
- `ingestion/cli/` — ingestion CLI (`python -m ingestion`): `parser.py` holds `build_parser`, `main.py` holds `main` and sequences `harvest()`, `build_index()`, `upsert_index()`, `sync.incremental_harvest()` and `delete_index_records()` over `ingestion/` package. Not run by app and not in serving image: `tools` Compose profile rebuilds same Dockerfile `INGEST=1` include package, so ingestion reuses cached torch layer instead downloading it twice. `main()` role, run history, and the single-writer lock: [README.md](README.md#observability); resumable state: [docs/DATA.md](docs/DATA.md#what-temp_dir-relocates).
- `service/watch/` — stdlib-only `/ready` poller run as the `watch` Compose service (`python -m service.watch`): `probe.py` reads the endpoint, `notify.py` posts webhook alerts, `loop.py` reports API health transitions and persisted blocked OAI record failures, and optionally POSTs alerts to `ALERT_WEBHOOK_URL`.

## Data prerequisites (the #1 startup failure)

- `./data/vector_db` is gitignored and required at startup. If absent, the app fails to boot (`RuntimeError` in `service/main.py`). `backend/data/` is tracked via `data/.gitkeep` (see [root AGENTS.md](../AGENTS.md#conventions)); do not remove it or revert the ignore rules to `/data/`.
- Ingest from `backend/` with `python -m ingestion --all`: four stages — harvest via OAI-PMH 2.0 (`https://eprints2.undip.ac.id/cgi/oai2`, `metadataPrefix=oai_dc`) into `data/temp/harvested.jsonl`, normalize into `normalized.jsonl`, filter into `filtered.jsonl` + `refined.json`, then embed `"{title_normalized}. {description_normalized}"` into Chroma while metadata keeps the original `title`/`description`. `--harvest` / `--normalize` / `--filter` / `--index` run one stage; `--status` and stage detail: [docs/DATA.md](docs/DATA.md).
- Every stage is resumable and its state lives under `TEMP_DIR`: resume, refusal, and `--fresh` rules are in [docs/DATA.md](docs/DATA.md#what-temp_dir-relocates) and [docs/DATA.md](docs/DATA.md#backing-up-and-swapping-the-vector-db).
- Backups, the operator-run directory swap, constraints, and `--upsert` in-place writes: [docs/DATA.md](docs/DATA.md#backing-up-and-swapping-the-vector-db) and [docs/DATA.md](docs/DATA.md#--upsert-re-embed-metadata-only-and-delete).
- The harvest cursor is the OAI response's own `<request resumptionToken>` (`_page_cursor`), **not** `sickle`'s `stream.resumption_token`: [docs/DATA.md](docs/DATA.md#page-cursor).
- Page fetch retry and backoff rules: [docs/DATA.md](docs/DATA.md#page-fetch-retry).
- `ingestion/index/` stable IDs, collection metadata, and full-rebuild rules: [docs/DATA.md](docs/DATA.md#stage-4--embed-and-index), [docs/DATA.md](docs/DATA.md#metadata-contract), [docs/DATA.md](docs/DATA.md#--upsert-re-embed-metadata-only-and-delete). Sync updates and deletions: [README.md](README.md#incremental-oai-pmh-20-sync); sync checkpoints and pending changes are shared under `TEMP_DIR`: [Blocked incremental syncs](docs/DATA.md#blocked-incremental-syncs).
- Insert batching and Chroma's batch cap: [docs/DATA.md](docs/DATA.md#stage-4--embed-and-index).
- `sickle` dependency: [docs/DATA.md](docs/DATA.md#rebuilding-from-scratch).
- Embedding model (`sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`) downloads at startup. Docker sets `HF_HOME=/model-cache` backed by the named `model_cache` volume so restarts don't re-download; local runs use the default HF cache.
- Ingestion and the app must use the same model, or stored vectors won't match query vectors; collection metadata and the shared `SETTINGS` object: [docs/DATA.md](docs/DATA.md#metadata-contract), [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#settings); startup mismatch warning: [README.md](README.md#configuration); `index up to date`: [docs/DATA.md](docs/DATA.md#rebuilding-from-scratch).

## Commands

```bash
pip install -r requirements.txt
python -m ingestion --all                     # only when data/vector_db/ is missing
uvicorn service.main:app --reload --port 8000 --env-file .env   # local dev; run from backend/
pip install -r requirements-dev.txt && pytest   # tests (no model download needed)
cp .env.example .env                       # then fill GEMINI_API_KEY and GEMINI_MODEL
docker compose -f docker/docker-compose.yml --env-file .env up --build        # serves service/main.py on :8000 (needs .env)
APP_UID=$(id -u) docker compose -f docker/docker-compose.yml --env-file .env up -d --build --wait   # writable mount, waits for health
docker compose -f docker/docker-compose.yml --env-file .env --profile tools run --rm tools --all      # harvest + embed, no local Python
docker compose -f docker/docker-compose.yml --env-file .env --profile tools run --rm tools --query "..."  # see docs/ARCHITECTURE.md#dependency-rule
CUDA_TAG=cu126 in .env, then `build tools`, then this run with -f docker/docker-compose.gpu.yml  # GPU ingestion in Docker
```

- GPU builds, `CUDA_TAG` vs `EMBED_DEVICE`, overlay rationale, and build errors: [README.md](README.md#gpu).

- Run uvicorn from `backend/`: relative paths and `CHROMA_DB_PATH` are in [README.md](README.md#configuration).
- `pytest` is the only configured tool; no linter, formatter, or typechecker. Running the suite, including without local Python, is in [docs/TESTING.md](docs/TESTING.md#running-suite). Shell quoting through `wsl.exe` from PowerShell mangles `sh -c "…"` one-liners — put multi-step commands in a script file instead.
- LLM (Google Gemini via `google-genai`, `GEMINI_API_KEY` / `GEMINI_MODEL`, `list_only` fallback, no automatic retry): [README.md](README.md#configuration) and [docs/API.md](docs/API.md#example-list_only-llm-failed). Never commit `.env` (it is gitignored).
- `requirements.txt` is range-pinned (`chromadb>=1.5,<2`, `sentence-transformers>=6,<7`); code depends on Chroma 1.x APIs. `docker/docker-compose.yml` bind-mounts `../data` (ChromaDB needs write access; `/ready` reads `history.json` and `oai_sync_failure.json` from `TEMP_DIR`, which `api` and `tools` both resolve inside that mount), so the host data is what the container reads; build with `APP_UID=$(id -u)` so the container can write it. LLM budget is `LLM_TIMEOUT_SECONDS` (default 15; measured: real calls 1-7 s, tail past 8 s).

## Observability

- Both entry points call `common.log.configure_logging`, so `LOG_LEVEL`, `LOG_FORMAT=text|json`, and `LOG_FILE` apply everywhere.
- Logging contract — event names, structured event data, progress fields, `run_id`, `X-Request-ID`, bounded logs — in [README.md](README.md#observability). Keep code and tests consistent with it when changing `common/log.py` or ingestion logging.
- Every scanned harvest/sync record is accounted for in the final stage line: `scanned` equals `kept` plus `dropped_total`, with `dropped` broken down by reason. Harvest reasons include deleted, unsuitable, duplicate, and parse error; parse warnings include record identifiers. A malformed sync record is counted as blocked and prevents checkpoint advancement. A record the harvester cannot parse is skipped with `harvest skipped record | id=…, reason="…"` and counted in `records_skipped`, rather than aborting the run. A record with no metadata at all (deleted) is skipped silently.
- Single-writer `ingest_lock()` guard (`flock`, exit 2, never bypass by deleting the lock): [README.md](README.md#observability).
- A successful run whose history append fails logs one `ingest history write failed` ERROR line and still exits 0. History contract: [backend/README.md](README.md#observability). Malformed `--sync` records: [Blocked incremental syncs](docs/DATA.md#blocked-incremental-syncs).

## API contract

- `GET /api/v1/journals` — JSON:API 1.1 search, query parameters, response document, status matrix, citations: [docs/API.md](docs/API.md#get-apiv1journals).
- `threshold` is a minimum similarity; bounds/default and empty-result rule: [docs/API.md](docs/API.md#scoring-similarity-not-distance), [docs/API.md](docs/API.md#get-apiv1journals), [README.md](README.md#why-the-default-is-060).
- `data[]` resource shape, `meta.rank`/`score`, id resolution, `missing_identity`: [docs/API.md](docs/API.md#get-apiv1journals), [docs/API.md](docs/API.md#errors).
- `GET /health` liveness: [docs/API.md](docs/API.md#get-health).
- `GET /ready` readiness and 503 `problems`: [docs/API.md](docs/API.md#get-ready).
- Candidate pool, `meta.page.total`, and pagination ceiling: [docs/API.md](docs/API.md#pagination-and-metapagetotal).
- Media types and error envelope: [docs/API.md](docs/API.md#errors).
- Chroma metadata read tolerance and change-together rule: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#metadata-shape).
