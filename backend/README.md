# Undip Research Semantic Search API

A small FastAPI service that answers free-text questions over a harvested
corpus of Universitas Diponegoro eprints (47,993 records in the shipped build;
`INGEST_TARGET` still defaults to a 1,000-record sample). It embeds the query,
searches a local ChromaDB collection by cosine similarity, returns the matching
papers, and — when a Gemini key is configured — adds an AI summary whose claims
are cited against the papers that were actually retrieved.

> **Status: prototype.** Built for a project demo, not a production deployment.
> See [Known limitations](#known-limitations) before relying on it.

## How it works

```mermaid
sequenceDiagram
    participant C as Client
    participant A as FastAPI
    participant E as SentenceTransformer
    participant D as ChromaDB
    participant G as Gemini

    C->>A: GET /api/v1/journals?filter[q]=…&filter[threshold]=…
    A->>E: encode(query)
    E-->>A: 384-dim vector
    A->>D: query(vector, n_results=100)
    D-->>A: metadatas + cosine distances
    A->>A: similarity = 1 - distance, keep >= threshold
    alt nothing passes the threshold
        A-->>C: meta.status=no_results + guidance
    else at least one paper
        A->>G: prompt(query, top 5 papers)
        alt summary ok
            G-->>A: text with [n] citations
            A-->>C: meta.status=full
        else error or 15 s timeout
            A-->>C: meta.status=list_only + summary_error
        end
    end
```

The service never fails a search because the LLM failed: the worst case is
`meta.status=list_only`, which still returns the ranked papers.

## Quick start (local)

**Prerequisites**

- Python 3.11+
- The vector database in `./data/vector_db` — **the app refuses to start
  without it**. See [docs/DATA.md](docs/DATA.md) for how to build it.
- `GEMINI_API_KEY` and `GEMINI_MODEL` in `.env` (optional; without them the API
  still works and returns `status=list_only`).

```bash
cp .env.example .env                      # fill in both Gemini values
pip install -r requirements.txt
python -m ingestion --all                    # only if data/vector_db/ is missing
uvicorn service.main:app --reload --port 8000 --env-file .env
```

`--env-file` is required locally: the app reads plain environment variables and
does not load `.env` by itself (Docker Compose injects the file for you). Without
it, searches still work but every response is `list_only`.

`CHROMA_DB_PATH` is relative, so always start uvicorn from this directory
(`backend/`).

**Verify it works**

```bash
curl http://localhost:8000/health
# {"status":"ok","documents":1000,"llm_configured":true,"metric":"cosine"}
# documents = however many records your harvest produced

curl -G http://localhost:8000/api/v1/journals \
  --data-urlencode "filter[q]=faktor risiko stunting balita" \
  --data-urlencode "filter[threshold]=0.60"
```

Interactive docs are served at `http://localhost:8000/docs`; the machine-readable
schema is at `/openapi.json`.

## Quick start (Docker)

```bash
cp .env.example .env   # docker compose fails without this file
APP_UID=$(id -u) docker compose -f docker/docker-compose.yml --env-file .env up -d --build --wait
```

This builds and serves `service/main.py` on <http://localhost:8000>, and returns only once
the container is healthy. Override the published port with `API_PORT` (Compose
maps `${API_PORT:-8000}:8000`) and the first-start grace period with
`HEALTH_START_PERIOD` (default `120s`).

`--env-file .env` is not optional. `-f docker/docker-compose.yml` makes `docker/`
the project directory, so Compose looks for `docker/.env` when it substitutes
`${APP_UID}`, `${API_PORT}` and `${HEALTH_START_PERIOD}`. That file does not
exist, and every one of those would fall back to its default *silently* — the
container still receives the value through `env_file: ../.env`, which is why
`docker inspect` looks correct while `start_period` stays at `120s`. Omitting the
flag is how a slow first model load turns into a spurious `unhealthy`.

The Compose project is `aisen`, so the container is `aisen-api`, the network
`aisen_default`, and the model cache volume `aisen_model_cache`. Those names are
deliberately shared with `frontend/docker-compose.yml`, which proxies `/api` to
`http://aisen-api:8000` — so the UI reaches this container by name, without CORS
and without publishing the API port to the browser's machine.

`APP_UID` makes the container run as your own user, so it can write the
bind-mounted `./data/vector_db`. On PowerShell:
`$env:APP_UID=1000; docker compose -f docker/docker-compose.yml --env-file .env up -d --build --wait`.

If the UID does not match, `docker-entrypoint.sh` stops the container before
ChromaDB is opened and prints the owner UID, the container UID, and the exact
command to fix it — instead of the raw `attempt to write a readonly database`
traceback. The default is `10001`, so a plain `docker compose -f
docker/docker-compose.yml up` always starts the guard path rather than depending
on the host UID.

The collection has to exist before the server starts: build it on the host with
`python -m ingestion --all`, or use the Docker-only path below.

The embedding model is cached in the `model_cache` volume, prefixed with the
Compose project name (`aisen_model_cache`). Renaming the project starts from an
empty cache and redownloads the ~470 MB model once. Changing `APP_UID` leaves
that volume owned by the previous user; either hand it to the new one, which
keeps the download —

```bash
docker compose -f docker/docker-compose.yml --env-file .env down
docker run --rm -v aisen_model_cache:/model-cache busybox chown -R "$(id -u):$(id -g)" /model-cache
```

— or delete it with `docker volume rm aisen_model_cache` (equivalently
`docker compose -f docker/docker-compose.yml --env-file .env down -v`) and pay the download again.

### Ingesting without installing Python on the host

The serving image does not contain the `ingestion/` package. A second Compose service,
`tools`, builds the same Dockerfile with `INGEST=1` — so the heavy torch layer is
reused rather than downloaded twice — and runs the script with the repository
mounted:

```bash
docker compose -f docker/docker-compose.yml --env-file .env --profile tools run --rm tools --all
docker compose -f docker/docker-compose.yml --env-file .env --profile tools run --rm tools --query "analisis kualitas air sungai"
```

`--profile tools` is needed because the service is hidden by default, so a plain
`docker compose -f docker/docker-compose.yml --env-file .env up` still starts only the API. This
is the Docker-only path: no `pip install`, and `--query` uses the same
`rank_results()` as `GET /api/v1/journals`, so its scores match the API exactly.


For the one-time migration from an older positional-ID collection, run a full
index build once. After that, `--upsert` brings the collection in line with
`data/temp/refined.json`: it adds new records, re-embeds records whose
normalized text changed, updates metadata without re-embedding when only
metadata changed, and deletes records that left the corpus:

```bash
docker compose -f docker/docker-compose.yml --env-file .env --profile tools run --rm tools --index
docker compose -f docker/docker-compose.yml --env-file .env --profile tools run --rm tools --upsert
```

An unchanged record is skipped. A metadata-only change updates Chroma metadata
without re-embedding the abstract. A deletion set larger than 10% of the
collection is refused unless `--allow-mass-delete` is passed, so a truncated
corpus cannot wipe the index in one run. `--upsert` refuses when the
collection's `filter_version` differs from the corpus's; rebuild with `--index`
after a filter change.

### Incremental OAI-PMH sync

Before the first sync, establish a complete baseline with OAI identifiers and a
stable-ID Chroma collection. For the full repository, make sure
`INGEST_TARGET` is high enough (the current corpus is about 48,000 records), then
run the full harvest and index once:

```bash
docker compose -f docker/docker-compose.yml --env-file .env --profile tools run --rm tools --all --target 48000
```

After that, run:

```bash
docker compose -f docker/docker-compose.yml --env-file .env --profile tools run --rm tools --sync
```

`--sync` reads the OAI-PMH `Identify` response to choose the repository's
declared datestamp granularity. On the first run after the full baseline, it
starts from the newest usable `oai_datestamp` in `data/temp/harvested.jsonl`, with a
two-day overlap to cover changes near the end of the baseline harvest (clamped
to the endpoint's `earliestDatestamp`). If the baseline has no usable
datestamps, it safely falls back to `earliestDatestamp`. Later runs use the
saved checkpoint with the same two-day overlap. Sync appends changes to
`data/temp/harvested.jsonl`, advances the checkpoint in
`data/temp/harvest_state.json` (the harvest watermark), then upserts changed
records and removes returned tombstones from Chroma. A pending change journal
in `data/temp/oai_sync_pending.json` makes interrupted updates replayable.

Deletion detection depends on the repository's `deletedRecord` policy. A policy
of `no` means OAI-PMH cannot report withdrawals; `transient` tombstones are
not guaranteed to remain available indefinitely. The actual Undip policy and
granularity are checked at runtime by `--sync`.

### Enabling the Ofelia schedule (opt-in)

The scheduled job is configured on the `ofelia` service, but that service is
hidden behind the Compose profile `scheduled`. A normal `docker compose up`
does **not** start the scheduler.

After the baseline migration and at least one successful manual `--sync`,
build the ingestion image:

```bash
APP_UID=$(id -u) docker compose -f docker/docker-compose.yml --env-file .env --profile tools build tools
```

The scheduled one-shot container uses the built `aisen-tools:latest` image; it
mounts `data/`, not the host's `ingestion/` source tree. Rebuild this image after
changes to ingestion code, the Dockerfile, or installed dependencies, before
the next scheduled run. Restarting Ofelia alone does not update the image.

The build-time `APP_UID` must match the numeric owner of the host `data/
directory. The image entrypoint checks write access before the job runs; a
mismatch prevents the scheduled sync from writing its corpus, Chroma database,
and checkpoint. On Linux/WSL, the command above uses your current UID, which
should own `data/`. In PowerShell, set `$env:APP_UID` to the UID that owns the
mounted directory (the quick-start instructions use `1000`). Keep this value
the same when rebuilding the tools image.

Then explicitly start Ofelia:

```bash
docker compose -f docker/docker-compose.yml --env-file .env --profile scheduled up -d ofelia
```

The default schedule is `0 0 2 * * *` — every day at 02:00 WIB. Change
`OFELIA_SYNC_SCHEDULE` in `.env` to use another schedule; Ofelia 0.3.x expects
six cron fields, including seconds. The job uses `no-overlap` so a long sync
does not start a second run in parallel.

**Scheduled ingestion currently runs on the CPU.** The Ofelia job passes
`EMBED_DEVICE=cpu` explicitly to its one-shot container, so changing
`EMBED_DEVICE` in `.env` or using the GPU overlay for the `tools` service does
not change the scheduled job. `CUDA_TAG` only selects the Torch build in the
image; it does not enable GPU access for the Ofelia-launched container.

Check scheduler output with:

```bash
docker compose -f docker/docker-compose.yml --env-file .env --profile scheduled logs -f ofelia
```

Stop automatic runs without removing any ingestion data:

```bash
docker compose -f docker/docker-compose.yml --env-file .env --profile scheduled stop ofelia
```

The job-run container reuses the built `aisen-tools:latest` image and mounts
the same host `data/` directory and model-cache volume. It writes logs to
container stdout, so inspect the run container logs via Docker when a sync
starts. The Ofelia service mounts `/var/run/docker.sock`; access to that socket
grants broad control over the Docker daemon, so keep the scheduler limited to
trusted operators.

Until the baseline, manual sync, and actual server execution are verified,
leave the `scheduled` profile stopped.

For a demo, running uvicorn directly is simpler and has fewer moving parts.

## Configuration

Everything is optional: with an empty `.env` the service runs on the defaults
below, which are the values that were measured and shipped. Set only what you
need. `.env.example` is the full inventory with the reasoning for each value.

| Variable | Default | Meaning |
|---|---|---|
| `GEMINI_API_KEY` | — | Google Gemini API key. Without it summaries are disabled |
| `GEMINI_MODEL` | — | Model name, e.g. `gemini-2.5-flash`. A wrong name does not break startup — `GET /api/v1/journals` returns `list_only` pointing at this variable |
| `EMBEDDING_MODEL` | `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` | Must match the model the collection was built with. A mismatch is logged at startup |
| `EMBED_DEVICE` | `auto` | `auto`, `cpu` or `cuda`. `auto` uses CUDA when torch can see a GPU; `cuda` fails at load time on a CPU-only build instead of falling back. Host runs only — the Compose files pin it for Docker |
| `CUDA_TAG` | `cpu` | Torch wheel for the `tools` image: `cpu` or `cu126` for GPU ingestion. Read by Docker Compose, ignored by host runs. Changing it needs `build tools` |
| `CHROMA_DB_PATH` | `./data/vector_db` | ChromaDB directory, relative to `backend/` |
| `CHROMA_COLLECTION` | `undip_research_search` | Collection name |
| `SEARCH_N_RESULTS` | `100` | Candidates fetched per query; also the maximum result count |
| `THRESHOLD_MIN` / `THRESHOLD_MAX` | `0.1` / `0.9` | Accepted range for the request's `threshold` |
| `THRESHOLD_DEFAULT` | `0.60` | Applied when a request omits the threshold |
| `SUMMARY_TOP_K` | `5` | Results handed to the LLM; must be ≤ `SEARCH_N_RESULTS` |
| `LLM_TIMEOUT_SECONDS` | `15` | Gemini budget before falling back to `list_only` |
| `RATE_LIMIT_PER_MINUTE` | `60` | Per client IP requests per minute on `GET /api/v1/journals`; `<= 0` disables. Exceeding returns `429` `rate_limited` with `Retry-After` |
| `RATE_LIMIT_LLM_PER_MINUTE` | `10` | Separate per client IP budget for the Gemini summary step; `<= 0` disables. Exceeding returns `list_only` with `summary_error` instead of `429` |
| `CORS_ALLOW_ORIGINS` | — (none) | Comma-separated allowed origins; `*` allows every origin; empty keeps no origins |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |
| `LOG_FORMAT` | `text` | `text` for `[timestamp] [LEVEL] [logger]: message` followed by `event=...` and flattened `key=value` data; `json` for one JSON object per line when a collector reads it |
| `LOG_FILE` | — | Also append logs to this file, e.g. `logs/aisen.log` |
| `TZ` | — (Compose: `Asia/Jakarta`) | IANA zone for the local clock. It sets the zone of application log timestamps and of the Ofelia cron schedule. Empty leaves the host's local zone unchanged |
| `OAI_ENDPOINT` | `https://eprints2.undip.ac.id/cgi/oai2` | Harvest source |
| `INGEST_TARGET` | `1000` | Valid records to harvest |
| `INGEST_JSON_PATH` | `data/documents.json` | Legacy pre-filter corpus path. The index now reads the filter's `TEMP_DIR/refined.json`; this setting still locates `history.json` and the sync failure marker |
| `INSERT_BATCH_SIZE` | `1000` | Records per ChromaDB insert (cap ≈ 5,461) |
| `EMBED_BATCH_SIZE` | `64` | Documents per embedding batch |
| `PROGRESS_INTERVAL_SECONDS` | `5` | Minimum seconds between progress lines in long-running loops |
| `EMBED_CHUNK_SIZE` | `5000` | Encode and log in chunks of N documents |
| `MIN_DESCRIPTION_CHARS` | `50` | Harvest filter: skip shorter abstracts |
| `TEMP_DIR` | `data/temp` | Resume state (harvest journal + cursor, index phase + vector cache) and the ingest lock |
| `WATCH_INTERVAL_SECONDS` | `30` | `watch` service poll interval for `/ready` |
| `WATCH_TIMEOUT_SECONDS` | `5` | `watch` service request timeout |
| `OFELIA_SYNC_SCHEDULE` | `0 0 2 * * *` | Daily incremental sync schedule (six cron fields incl. seconds); only used with the opt-in `scheduled` profile |
| `ALERT_WEBHOOK_URL` | — | Optional webhook for API health changes and blocked OAI sync alerts |

Ingestion flags (`--target`, `--endpoint`, `--json`, `--db`, `--progress-interval-seconds`,
`--embed-chunk-size`, `--fresh`) still override the corresponding variables for a
single run. The `--upsert` flag selects the incremental index-update path; it
requires an index previously built with stable OAI record IDs. Unlike the other
commands, `--sync` refuses per-run `--json` or `--db` overrides: its checkpoint
and pending journal are shared under `TEMP_DIR` and must stay bound to the
configured `INGEST_JSON_PATH` and `CHROMA_DB_PATH`. Change those environment
settings and use a separate `TEMP_DIR` when intentionally changing the sync target. `--fresh` is also the only flag without an environment equivalent:
it exists to discard `TEMP_DIR`, so it is a per-run decision, not configuration.

Invalid combinations stop the process at import time with a message naming the
offending variable — for example `THRESHOLD_DEFAULT` outside `MIN..MAX`,
`SUMMARY_TOP_K > SEARCH_N_RESULTS`, or an unknown `LOG_LEVEL`. Nothing starts
half-configured.

Variables are read once at import. Locally `.env` is loaded by
`uvicorn --env-file .env`; Docker Compose loads it via `env_file:`. Editing the
file requires a restart either way. `.env` is git-ignored; never commit it.

### GPU

`EMBED_DEVICE` decides where the model runs. `auto` (the default) uses CUDA when
the installed torch can see a GPU and the CPU otherwise; `cpu` forces the CPU;
`cuda` is a promise — it fails at load time rather than falling back, so a slow
run is never silently a CPU run. The resolved device is logged
(`model ready | device=cuda`) and recorded in `history.json`, which is what
answers "was that build CPU or GPU" once the logs are gone.

The Docker image installs CPU-only torch by default, and the `api` service is
pinned to `EMBED_DEVICE=cpu` because a query embeds one short string. GPU
ingestion is either a host-side run:

```bash
pip install torch --index-url https://download.pytorch.org/whl/cu126  # match your driver
EMBED_DEVICE=auto python -m ingestion --index
```

or the same `tools` image built with a CUDA wheel and given the card. `CUDA_TAG`
in `.env` is the only build argument; it defaults to `cpu`, and `cu126` is the
CUDA 12.6 index — the only CUDA 12 index that reaches far enough back for a
Pascal card like the GTX 1050. Measured on a GTX 1050 with `torch 2.14.1+cu126`:

| device | 2,000 documents | docs/s | full 47,993 build |
| --- | --- | --- | --- |
| CPU (this machine) | 85.6 s | 23.4 | ~40 min |
| GTX 1050 (`cuda`) | 13.0 s | 154 | ~5 min |

6.5×, and the batch size barely matters on the card (`batch=32` and `batch=128`
both land at ~154 docs/s), so `EMBED_BATCH_SIZE` stays at the CPU-friendly
default. Don't read `torch.cuda.get_arch_list()` as a gate: this wheel lists
`sm_50…sm_90` with no `sm_61`, but `sm_60` cubins run on 6.1 hardware, and the
matmul probe plus a real encode both ran on the card. Run the encode, not the
list.

```bash
# CUDA_TAG=cu126 in backend/.env first, then build once:
APP_UID=$(id -u) docker compose -f docker/docker-compose.yml \
  -f docker/docker-compose.gpu.yml --env-file .env --profile tools build tools
APP_UID=$(id -u) docker compose -f docker/docker-compose.yml \
  -f docker/docker-compose.gpu.yml --env-file .env --profile tools run --rm tools --index
```

`run` reuses the image it already has, so a `CUDA_TAG` change without `build`
encodes on the CPU with the old image — the log line `embedding device |
device=cpu` is the tell.

`docker/docker-compose.gpu.yml` is separate because `gpus: all` makes Docker
refuse to create the container where the NVIDIA runtime is absent, and `tools`
is also how the tests run on a CPU-only host. The overlay sets
`EMBED_DEVICE=cuda`, so an image that cannot see the card fails at load time
instead of encoding for an hour on the CPU.

The Compose files own `EMBED_DEVICE` for Docker runs: `tools` pins `cpu`, the
overlay pins `cuda`, and `api`/`watch` pin `cpu` in their build args. `.env`'s
`EMBED_DEVICE` is therefore for host runs only — it is also exported into the
containers' environment by `env_file`, which is why the build args pin
`CUDA_TAG` instead of inheriting it. One consequence: a `cu126` `tools` image
built without the overlay encodes on the CPU, because `tools` still says `cpu`.

## API at a glance

| Endpoint | Purpose |
|---|---|
| `GET /api/v1/journals` | JSON:API semantic search over the indexed papers, with optional AI summary |
| `GET /health` | Liveness only: process is up, version and uptime. No database work |
| `GET /ready` | Readiness: collection open, non-empty, cosine, model matched; `503` with `problems` otherwise |

Full contract — every field, every status, every error, and the
distance-vs-similarity rule that trips everyone up — is in
[docs/API.md](docs/API.md).

## Why the default is 0.60

`threshold` is a **minimum similarity**, not a distance: higher means stricter.
It is a relevance gate, not a knob for "make sure something comes back". An
empty result is a valid answer.

The default (`0.60`, `THRESHOLD_DEFAULT` in `common/config.py`) was measured on the
**full 47,993-record collection**, not guessed and not inherited from the old
1,000-record sample. The method: score phrasal queries that should match and
off-topic queries that should not, then place the threshold in the gap **only if
the two bands separate**.

Measured on all 47,993 records with the real model:

| Query | Best score | 100th score |
|---|---|---|
| `coral reef ecosystem` | 0.8395 | 0.5503 |
| `analisis kualitas air sungai` | 0.7867 | 0.6266 |
| `faktor risiko stunting pada balita` | 0.7396 | 0.6035 |
| `harga bitcoin hari ini` (present in corpus: crypto-law papers) | 0.6945 | — |
| `cara membuat kue ulang tahun` (off-topic) | 0.5592 | — |
| `resep rendang padang` (off-topic) | 0.5379 | — |
| `jadwal sepak bola liga inggris` (off-topic) | 0.4924 | — |
| one word `stunting` | 0.5265 | — |

Off-topic noise tops out at **0.559**, and all three relevant phrases clear
`0.60` with a full 100 results. `0.60` sits in that gap.

Two things this table makes explicit:

- **0.53 no longer works on the full corpus.** It let food-adjacent noise through
  — `resep rendang padang` returned a *mochi* thesis at 0.5379 — while a
  legitimate one-word query (`stunting`, 0.5265) fell below it. The old number
  came from a 1,000-doc sample and did not survive the corpus growing 48×.
- **More documents raises both bands.** Relevant phrases rose from 0.58–0.73 to
  0.74–0.84 because a larger corpus contains closer lexical matches; noise rose
  from ≤0.46 to ≤0.559 for the same reason. Do not assume the number is portable.

Single-word queries still fall below the gate on purpose: one word carries too
little context to be called relevant. Ask for what you want in a phrase instead
of lowering the bar — and accept an empty list when the corpus genuinely has
nothing.

If you change the corpus, the model, or the ingestion code, **re-measure before
trusting the constant**: run `python -m ingestion --query "<phrase>" --min-similarity 0`
for a few relevant and off-topic phrases and compare the reported similarities.
If the bands overlap, fix retrieval rather than inventing a threshold.

## Observability

Long-running work announces itself, so a silent process is never mistaken for a
hang:

- **Ingestion progress.** Long-running harvest, sync, journal, index, embedding,
  and upsert loops emit a heartbeat every `PROGRESS_INTERVAL_SECONDS` seconds (5 by
  default), including when records are rejected, deleted, duplicated, or
  unchanged. Progress events are logged at INFO, so use `LOG_LEVEL=INFO` or
  `DEBUG` to see them. A background heartbeat also covers slow source reads,
  embedding calls, and database batches. When a total is known, progress uses the same structured fields
  everywhere: `stage`, `done`, `total`, `percent`, `rate_per_s`, and
  `eta_s` (for example `stage=embedding, done=25000, total=47993,
  percent=52.1, rate_per_s=19.3, eta_s=1190`). An unknown total is emitted as
  null, alongside known counters such as `kept` and `dropped`. Resume lines
  use the same fields and include `reused`.
- **Stage timing and outcomes.** Each `stage complete` line reports its own
  `duration_s`; the final `ingest complete` line reports `run_duration_s`
  separately, plus `stage_durations_s`. Successful runs persist both to
  `data/history.json`. A failed OAI sync reports the scanned/kept counts and
  dropped reasons, including the record that blocked the checkpoint, without
  advancing that checkpoint.
- **Log shape.** Both formatters use the same structured event. Timestamps
  are local wall-clock time with millisecond precision and an explicit UTC
  offset, so `TZ=Asia/Jakarta` reads directly as WIB without manual
  conversion, and the offset keeps the instant unambiguous elsewhere. The text
  frame separates the date, time, and offset for scanning
  (`YYYY-MM-DD HH:MM:SS.mmm +07:00`); JSON keeps strict ISO-8601 so collectors
  parse one shape. `data/history.json` stays UTC on purpose: it is a machine
  record, not a display. Text output keeps a compact
  frame, phrase, and key/value data; nested values are flattened with
  dot-separated names:
  ```
  [2026-12-03 12:04:07.123 +07:00] [INFO] [ingest]: harvest progress | event="harvest_progress", stage="harvest", done=25000, total=47993, percent=52.1, rate_per_s=19.3, eta_s=1190
  ```
  JSON output has a stable envelope with `timestamp`, `severity`, `logger`,
  `event`, and a typed `data` object. Text quotes string values using JSON
  escaping, preserves numeric/boolean values, and renders nested fields such as
  `dropped.deleted=2`; JSON keeps the same nested structure and native types.
  Unknown non-JSON values fail explicitly rather than being silently stringified.
  Set `LOG_FORMAT=json` when a collector is reading the logs.
- **Event identity.** Every application log call supplies an explicit event token from the closed `EVENT_NAMES` registry in `common/log.py`. Event identity is defined by that token, not by the logger name, function name, or rendered message. Records without an event use `external_log`. An unrecognized token is retained as `invalid_event` data, emitted under `external_log`, and accompanied by a warning rather than causing the record to be dropped.
- **Ingestion run correlation.** Each ingestion execution gets a unique `run_id`, and every log record emitted in that execution carries the same value. Text traceback continuation lines repeat the identifier, so a run's full output can be isolated with one search. The active run marker and successful entry in `data/history.json` persist the identifier. When a later execution detects that the preceding run ended before completion, its warning includes the earlier identifier as `previous_run_id`. Each new execution gets a different ID. API `request_id` remains scoped to an individual request and is independent of the ingestion run ID.
- **Structured event data.** Put event-specific values in `extra_data`, not only in the human-readable message. JSON output stores these values under the `data` object; text output renders them as key/value pairs and flattens nested objects with dot-separated names. Numbers and booleans remain typed values in JSON, and strings use JSON escaping in text output.
- **One writer.** `ingestion/cli/main.py` takes the `flock` through `locking.ingest_lock` on `data/temp/.ingest.lock`; a second
  run exits immediately with `another ingest is already running (pid …)`
  instead of interleaving a delete with the other run's inserts.
- **Resumable stages.** Both long stages keep their progress under `data/temp/`
  and pick it up on the next run: the harvest journals every accepted record and
  stores its page cursor, the index build caches finished embedding chunks and
  skips rows already in the collection. `--harvest` therefore tops up to
  `--target` rather than starting over, and `--fresh` is the only way to discard
  that state. A `--fresh` run that drops a non-empty harvest journal logs
  `harvest journal discarded | records=<n>`, so the discarded count is visible.
  A resume is refused when the corpus fingerprint or model changes. The
  fingerprint covers the ordered stable record IDs and their content/metadata
  hashes, so a partial build cannot mix stale rows or metadata with new vectors.
  Successful `--upsert` runs refresh the full-corpus hash too, so a subsequent
  `--index` can recognize the updated corpus without re-embedding every record.
- **Persisted outcome.** Every *successful* run appends one entry to
  `data/history.json` (append-only JSONL, one line per run) with status, stage,
  timings, counts, skipped records, `documents_added`, and `resume_from`.
  `documents_added` is how many rows that run inserted into the collection
  (`documents_indexed` is the resulting size), so an incremental append is
  distinguishable from a rebuild that lands on the same total. `/ready` surfaces
  the last entry, so "did the last ingest work?" does not depend on scrollback
  from a `--rm` container. A failed run appends nothing and is reported by the
  final `INGEST FAILED` line.
- **Request correlation.** Every request gets an `X-Request-ID` (accepted from
  the caller or generated), echoed in the response and in each log line, and
  included in the JSON body of an unexpected `500`.
- **Configuration dump.** Startup logs the model, collection, threshold, log
  level, and LLM budget once, so a wrong `.env` is visible without guessing.
- **`watch` service.** Sits next to `aisen-api` and polls `/ready` every 30 s.
  It reports API health transitions and separately watches `oai_sync_failure`;
  a malformed OAI record blocks the sync checkpoint and triggers one webhook
  alert per distinct unresolved failure. A later successful sync clears the
  marker and sends a recovery notification. Set `ALERT_WEBHOOK_URL` to receive
  these alerts through Discord or a compatible webhook.
- **Bounded logs.** Both services use the `json-file` driver with `max-size: 10m`
  and `max-file: 3`, so logs cannot fill the disk.

`GET /health` is deliberately database-free (it backs the Compose healthcheck,
so a broken index never causes a restart loop). Use `GET /ready` for the facts
that decide whether searches can work.

## Sizing

The defaults are tuned for one modest machine. To move to another tier, change
only the six knobs below; everything else is either fixed or ingest-only.

Two facts invert the usual intuition, so start there:

- **`SEARCH_N_RESULTS` is the main per-query cost, and it is nearly free to cut.**
  Chroma fetches that many candidates and Python filters them by `threshold`. The
  threshold already decides relevance, so a smaller candidate pool changes *what
  is shown* far less than it changes *how much work each request does*.
- **`EMBED_*`, `INSERT_BATCH_SIZE` and `PROGRESS_INTERVAL_SECONDS` are ingest-only.** They
  change the memory peak and log volume of the `ingestion/` package and have zero
  effect on the serving container. Lowering them does not make the API cheaper.

### Fixed costs — no setting reduces these

| Cost | Value |
| --- | --- |
| Embedding model | `paraphrase-multilingual-MiniLM-L12-v2`, ~118M params, 384 dims, CPU torch |
| Vectors | 47,993 × 384 × 4 B ≈ **70 MB** raw float32 |
| Chroma on disk | **~1.5 GB** measured on a full build |
| Model load on boot | the longest startup step on CPU; `HEALTH_START_PERIOD` must exceed it |

The Chroma figure is measured, not derived: the old 2–3× raw-vector estimate
(~150–210 MB) holds only if the index were the float matrix alone, but Chroma
also persists the HNSW graph and its sqlite metadata/source store — hence the
1.5 GB total, of which `chroma.sqlite3` alone is 1.28 GB. Budget from the
measured build, not a multiplier.

### The six knobs

| Knob | What it trades |
| --- | --- |
| `SEARCH_N_RESULTS` | per-query work and result cap — the big serving lever |
| `SUMMARY_TOP_K` | prompt size, so Gemini latency and token cost (must be ≤ `SEARCH_N_RESULTS`) |
| `LLM_TIMEOUT_SECONDS` | how long a slow LLM is tolerated before `list_only` |
| `EMBED_BATCH_SIZE` | ingest memory peak; lower on a small-RAM machine |
| `EMBED_CHUNK_SIZE` | ingest memory held per chunk, and encode-line cadence |
| `HEALTH_START_PERIOD` | Compose start grace; too low turns slow model load into a restart loop |

### Tiers

**Low** — 2 vCPU, 2 GB RAM, no GPU. Startup is the risk here, not throughput.

```bash
SEARCH_N_RESULTS=25
SUMMARY_TOP_K=3
LLM_TIMEOUT_SECONDS=20
EMBED_BATCH_SIZE=16
EMBED_CHUNK_SIZE=1000
INSERT_BATCH_SIZE=500
PROGRESS_INTERVAL_SECONDS=5
LOG_LEVEL=INFO
LOG_FILE=logs/aisen.log
HEALTH_START_PERIOD=300s
```

**Medium** — 4 vCPU, 8 GB RAM, no GPU.

```bash
SEARCH_N_RESULTS=50
SUMMARY_TOP_K=5
LLM_TIMEOUT_SECONDS=15
EMBED_BATCH_SIZE=32
EMBED_CHUNK_SIZE=2000
INSERT_BATCH_SIZE=1000
PROGRESS_INTERVAL_SECONDS=5
LOG_LEVEL=INFO
LOG_FILE=logs/aisen.log
HEALTH_START_PERIOD=180s
```

**High** — 8+ vCPU, 16 GB RAM, GPU optional.

```bash
SEARCH_N_RESULTS=100
SUMMARY_TOP_K=8
LLM_TIMEOUT_SECONDS=15
EMBED_BATCH_SIZE=128
EMBED_CHUNK_SIZE=10000
INSERT_BATCH_SIZE=2000
PROGRESS_INTERVAL_SECONDS=5
LOG_LEVEL=INFO
LOG_FILE=logs/aisen.log
HEALTH_START_PERIOD=120s
```

### Invariants — `Settings.validate()` rejects these at startup

- `THRESHOLD_MIN < THRESHOLD_DEFAULT < THRESHOLD_MAX`
- `SUMMARY_TOP_K <= SEARCH_N_RESULTS`
- `INSERT_BATCH_SIZE <= 5461` (ChromaDB's batch cap)
- `EMBED_DEVICE` is one of `auto`, `cpu`, `cuda`
- `TZ`, when set, is an IANA zone name (`Asia/Jakarta`); empty is allowed

`THRESHOLD_DEFAULT` is **not** a sizing knob. It is measured on the full corpus
(relevant 0.74–0.84, noise ≤ 0.559); lowering it on a small machine to "get more
results" is the 0.53 bug that leaked food-adjacent noise. A smaller
`SEARCH_N_RESULTS` can legitimately return fewer results — that is a valid
answer, not a reason to loosen the threshold.

## Project structure

Modules are grouped by role. Imports are top-level (`from common.config import
SETTINGS`), so every command runs from `backend/`.

```
common/
  config.py                every configurable value, read once from the environment
  bookkeeping.py           run-bookkeeping filenames (history, marker, sync failure)
  device.py                resolves EMBED_DEVICE into the concrete torch device
  log.py                   text/json/file logging shared by the API and the ingester
service/
  main.py                  the service: lifespan, /api/v1/journals, /health, /ready
  middleware.py            request-id middleware, security headers, 500 handler
  openapi.py               custom OpenAPI document
  bookkeeping.py           run history and blocked-sync marker read for the API
  schemas.py, examples.py  response models and OpenAPI examples
  jsonapi/                 JSON:API protocol: errors, media types, params, resources
  search/                  ranking, Gemini summary (prompt/gemini/hints), rate limit, readiness
  watch/                   /ready poller: probe, notify, loop
ingestion/
  cli/                     CLI: build_parser, main, and stage sequencing
  harvest/                 OAI-PMH harvesting and resumable record checkpoints
  normalize/               stage 2: text cleanup and keyword audit
  filter/                  stage 3: version ladder, refine, verify, status
  index/                   Chroma collection build, full rebuild and upsert
  sync/                    incremental OAI-PMH update and deletion application
  support/                 paths, settings, locking, durable writes
  journal.py               harvest journal snapshot
  reporting.py             timestamps, durations, and per-run history entry
  seed_from_export.py      builds a collection from an exported records dump
docker/
  Dockerfile               CPU-only image, non-root user, INGEST arg for the tools image
  docker-compose.yml       aisen-api, `watch` service, `tools` ingest profile, model cache
  docker-entrypoint.sh     UID/writability guard, checked before the server starts
  .dockerignore            keeps .env, data/, and caches out of the build context
data/                      generated and git-ignored, except .gitkeep which keeps
                           the directory itself tracked (Docker would create a
                           missing bind-mount source as root)
tests/                     mirrors the package tree: common/, service/{,jsonapi,search,watch}/,
                           ingestion/{,cli,filter,harvest,index,normalize,support,sync}/,
                           support/ (shared fakes and helpers)
docs/                      API.md, DATA.md, OPERATIONS.md
pyproject.toml             pytest configuration (pythonpath, testpaths). No
                           [build-system] on purpose: nothing is packaged or
                           installed — the image binds the sources — so an
                           install step would misrepresent the deployment
.env.example               full configuration inventory
```

Modules are grouped by role, and the grouping carries one rule: `service/`
never imports `ingestion/`. The API does not need to harvest, and the ingester
reuses `service.search.ranking.rank_results` rather than the reverse, so the dependency
only ever points one way.

Compose lives in `docker/`, so its paths are relative to that directory and the
file has to be named when running a command:

```bash
docker compose -f docker/docker-compose.yml --env-file .env up -d --build --wait
docker compose -f docker/docker-compose.yml --env-file .env --profile tools run --rm tools --all
```

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `RuntimeError: ChromaDB collection 'undip_research_search' was not found` | Database missing, or uvicorn started from the wrong directory | Build the DB ([docs/DATA.md](docs/DATA.md)) and run from `backend/` |
| Startup hangs at "Waiting for application startup" with no further output | The repo sits on a network path (`\\wsl.localhost\...`, a share); SQLite blocks on it | Run uvicorn inside WSL, or copy the repo and the DB to a local disk |
| Startup takes minutes | First-time embedding-model download (~470 MB) | Wait once; the HuggingFace cache (or `model_cache` volume) is reused |
| `/ready` shows `"documents": 0` | Empty collection | Run `python -m ingestion --all` |
| `docker compose -f docker/docker-compose.yml --env-file .env up` logs `the data directory is not writable by this container` | Bind-mounted `./data` owned by a UID other than `APP_UID` (usually root, from Docker creating it) | The container prints the fix. On a fresh clone this should not happen: `data/.gitkeep` keeps the directory in git, owned by you. If it was deleted, `mkdir -p data && sudo chown -R "$(id -u):$(id -g)" data` |
| `/ready` shows `"metric": null` or something other than `cosine` | Collection built without `hnsw:space=cosine` | Rebuild the collection with `python -m ingestion --index`; scores are meaningless otherwise |
| An interrupted ingest left a partial corpus | The run was killed mid-stage | Re-run the same command; it resumes. Add `--fresh` to discard the state and start over |
| `status=list_only`, message "belum dikonfigurasi" | Gemini variables empty — often uvicorn started without `--env-file .env` | Set them, restart with `--env-file .env` |
| `status=list_only`, message about quota | Gemini 429 / rate limit | Wait, or raise the quota |
| `status=list_only`, message "Model LLM '...' tidak ditemukan" | Wrong `GEMINI_MODEL` | Use a currently available model name |
| `status=list_only`, message "tidak merespons tepat waktu" | Gemini was slower than 15 s | Retry; if it happens often, check quota and network |
| `status=no_results` on a one-word query | Short queries score much lower than phrases (one word `stunting` 0.53 vs 0.74–0.84 for phrases) | Ask in a phrase with more context; do not lower the threshold just to fill the list |
| `status=no_results` every time | Threshold too strict, or the corpus genuinely has no match | Score a phrase with `python -m ingestion --query "<phrase>"`; if nothing is close, the retrieval is the problem, not the threshold |
| `status=no_results`, `guidance` says "Belum ada dokumen" | Collection is empty | Run `python -m ingestion --all` |
| `docker compose -f docker/docker-compose.yml --env-file .env logs -f` shows an old traceback after a successful restart | `-f` replays the whole history, including the previous failed attempt | Use `docker compose -f docker/docker-compose.yml --env-file .env logs --tail 40 aisen-api`, and confirm with `docker inspect aisen-api --format '{{.State.Health.Status}}'` |
| `422 Unprocessable Content` | Empty/whitespace `query`, or `threshold` outside 0.1–0.9 | Fix the request body |
| Browser CORS error | Expected when `CORS_ALLOW_ORIGINS` is unset (no origins allowed by default) | Set `CORS_ALLOW_ORIGINS` to the browser origin and confirm the response carries `access-control-allow-origin` |

## Known limitations

- **Sample, not whole corpus, by default.** `INGEST_TARGET` defaults to 1,000
  records in OAI order, so a default ingest is an early-page sample rather than a
  random one. The measured 0.60 assumes the full ~47,993-record corpus; a small
  ingest shifts both bands down and needs re-measuring.
- **Truncated abstracts.** The embedding model truncates at 128 tokens, so
  stored vectors effectively represent the title plus the opening of the
  abstract.
- **Top 100 only.** The service always fetches 100 candidates and filters them in
  Python; there is no pagination or `offset`.
- **Threshold measured on one corpus.** `0.60` separates relevant from off-topic
  on the full 47,993-record collection; re-measure on a different corpus. See
  [Why the default is 0.60](#why-the-default-is-060).
- **No authentication or rate limiting.** Anyone who can reach the port can spend
  Gemini quota.
- **Ofelia scheduling is opt-in and not yet runtime-verified.** The Compose
  service has a daily `--sync` job, but it must be explicitly started with the
  `scheduled` profile after the baseline and a successful manual sync are verified.
- **Deletion detection depends on OAI policy.** A repository policy of `no`
  prevents OAI-PMH from reporting deletions; a `transient` policy does not
  guarantee tombstones remain available indefinitely.
- **One-time stable-ID migration.** An older positional-ID Chroma collection
  must be rebuilt with `--index` before `--upsert` or `--sync` can update it.
- **One process, one worker.** The model is loaded once per process.
- **No linter or lockfile.** Dependencies range-pinned only. CI runs `python -m pytest -q` `backend/` (`.github/workflows/tests.yml`).

## Data source and credits

Paper metadata comes from the Universitas Diponegoro eprints2 repository via
OAI-PMH (`https://eprints2.undip.ac.id/cgi/oai2`, `metadataPrefix=oai_dc`). Embeddings
use
[`sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`](https://huggingface.co/sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2).
Summaries are generated by Google Gemini.
