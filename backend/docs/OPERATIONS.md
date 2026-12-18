# Running the Backend

Operations guide for the FastAPI service: start it, verify it is ready, ingest
and update the corpus, watch it, and keep it healthy.

Companion pages:

- [../README.md](../README.md) — setup, configuration, sizing.
- [docs/DATA.md](DATA.md) — pipeline and storage contract.
- [docs/API.md](API.md) — wire contract for a client.
- [docs/ARCHITECTURE.md](ARCHITECTURE.md) — module seams.

Run every command from `backend/`.

## Starting the service

Locally:

```bash
uvicorn service.main:app --env-file .env
```

`--env-file` is required: the app reads plain environment variables and does not
load `.env` itself. Without it searches still work but every response is
`list_only`.

Under Docker:

```bash
APP_UID=$(id -u) docker compose -f docker/docker-compose.yml --env-file .env up -d --build --wait
```

`--env-file` is not optional here either: `-f docker/docker-compose.yml` makes
`docker/` the project directory, so Compose would otherwise interpolate
`${APP_UID}`, `${API_PORT}` and `${HEALTH_START_PERIOD}` from defaults.

The entrypoint checks that the bind-mounted data directory is writable by the
container UID before Chroma is opened: it checks both `CHROMA_DB_PATH` and its
parent directory. On a mismatch it prints `ERROR: the data directory is not
writable by this container.`, the directory UID, the container UID, and the fix
(`Linux/WSL : sudo chown -R $(id -u):$(id -g) data`), then exits 1.

Startup (the lifespan hook) logs the configuration, opens the collection, then
loads the embedding model. A missing collection is fatal and names the fix:

```
ChromaDB collection '<name>' was not found in '<path>'. Check CHROMA_DB_PATH and run `python -m ingestion --all` first.
```

A missing Gemini key or model is not fatal: the service starts and logs
`AI summaries disabled, the API returns the journal list only`.

## Verifying deployment

| Endpoint | Answers | Notes |
|---|---|---|
| `GET /health` | Is the process up? | Liveness only: `{status, version, uptime_s}`. No database work |
| `GET /ready` | Can it answer searches? | Readiness; `200` or `503` with `problems` |
| `GET /docs` | Interactive docs | Swagger UI |
| `GET /openapi.json` | Machine-readable schema | `app.openapi()` |

`/ready` returns `200` with `{status, documents, metric, model, max_seq_length,
max_position_embeddings, version, uptime_s, llm_configured, last_ingest,
oai_sync_failure, problems}` when the collection is open, non-empty, built with
`hnsw:space=cosine`, and the recorded model matches `EMBEDDING_MODEL`; otherwise
`503` with a `problems` list. The four problem strings are:

- `collection unavailable`
- collection is empty: ``run `python -m ingestion --all` (or the tools profile) before serving searches``
- `collection does not use hnsw:space=cosine: similarity scores are meaningless`
- `collection was built with model '<x>' but EMBEDDING_MODEL is '<y>': re-run 'python -m ingestion --index'`

Each is emitted verbatim by `service/search/readiness.py`; the strings are the
`/ready` contract, so match on them exactly.

```bash
curl http://localhost:8000/ready
# 200: "status":"ok", "documents":<count>, "metric":"cosine", "problems":[]
```

A failed ingest does not fail readiness; a blocked OAI sync is reported in
`oai_sync_failure` without turning a healthy search index into a `503`.

## Ingesting and updating

The full pipeline in four stages is:

```bash
python -m ingestion --all
```

The individual stages are `--harvest`, `--normalize`, `--filter` and `--index`.
The stage semantics, artifacts and resume state are in [docs/DATA.md](DATA.md).

Updating an existing index in place, after the records change:

```bash
python -m ingestion --upsert
```

`--upsert` writes in place, so stop the API first. It refuses a collection whose
`filter_version` differs from the corpus's; rebuild with `--index` after a
filter change. A deletion set larger than 10% of the collection is refused
unless `--allow-mass-delete` is passed, so a truncated corpus cannot empty the
index in one run.

Incremental changes from the OAI feed:

```bash
python -m ingestion --sync
```

`--sync` applies OAI-PMH updates and deletion headers, a checkpoint and pending
journal shared under `TEMP_DIR`. It refuses `--json` and `--db` overrides
(message starts `--sync must use configured INGEST_JSON_PATH and
CHROMA_DB_PATH`) because the checkpoint is bound to the configured corpus and
database. See [Blocked incremental syncs](DATA.md#blocked-incremental-syncs).

Other flags: `--query TEXT` runs the same `rank_results` API and prints
`[rank] score title`; `--status` prints per-stage counts and hashes; `--fresh`
discards resume state; `--full` with `--sync` refetches the whole repository.

Flag mutual exclusion (`ingestion/cli/main.py`):

- no operation flag → error listing the nine operation flags
- `--status` cannot be combined with other operation flags; it is read-only — no
  lock, no history entry
- `--sync` cannot be combined with other operation flags
- `--full` requires `--sync`
- `--limit` requires `--normalize` or `--all`

Exit codes: `0` success, `1` other failure, `2` the ingest lock is held.

Full flag reference and stage detail: [docs/DATA.md](DATA.md).

## Monitoring

The `watch` Compose service (`python -m service.watch`) polls `/ready` and
reports only health transitions. Its environment:

| Variable | Default | Meaning |
|---|---|---|
| `WATCH_URL` | `http://127.0.0.1:8000/ready` | Endpoint to poll (`watch` service sets `http://aisen-api:8000/ready`) |
| `WATCH_INTERVAL_SECONDS` | `30` | Poll interval |
| `WATCH_TIMEOUT_SECONDS` | `5` | Request timeout |
| `ALERT_WEBHOOK_URL` | — | Optional webhook |

Webhook alerts fire on an API health transition (down and recovery) and on a
blocked OAI sync: one alert per distinct unresolved failure, plus a recovery
when a successful sync clears it. The payload is
`{"content": ..., "text": ...}`; a failed webhook logs `webhook failed` and the
loop continues.

Log shape, event names and progress fields:
[../README.md#observability](../README.md#observability). Set `LOG_FORMAT=json`
when a collector reads the logs.

Two records drive `/ready`: `history.json` (`last_ingest`, appended once per
successful run) and the sync failure marker (`oai_sync_failure`). Their paths
live under `TEMP_DIR`; see
[What `TEMP_DIR` relocates](DATA.md#what-tempdir-relocates). A failed run
appends no history entry.

## Scheduled sync (opt-in)

The `ofelia` service is hidden behind the Compose profile `scheduled`; a plain
`docker compose up` does not start it.

The scheduler reads its job labels from the `ofelia` container itself: the job
runs `aisen-tools:latest` with `python -m ingestion --sync`, on the schedule
`${OFELIA_SYNC_SCHEDULE:-0 0 2 * * *}` (six cron fields, seconds included), with
`no-overlap: "true"` so a long sync does not start a second run in parallel. It
mounts `/var/run/docker.sock` to discover jobs and launch the one-shot
container.

Scheduled runs are CPU-only: the job passes `EMBED_DEVICE=cpu` explicitly.
Rebuild the `tools` image after ingestion-code or dependency changes, before the
next scheduled run. The full procedure — build, start, logs, stop — is in the
README section [Enabling the Ofelia
schedule](../README.md#enabling-the-ofelia-schedule-opt-in).

## Configuration guardrails

`Settings.validate()` rejects at import: threshold bounds and the default inside
them, `SEARCH_N_RESULTS >= 1`, `SUMMARY_TOP_K` between 1 and `SEARCH_N_RESULTS`,
`LLM_TIMEOUT_SECONDS > 0`, `LOG_LEVEL` and `LOG_FORMAT` allowed values,
`EMBED_DEVICE` one of `auto`/`cpu`/`cuda`, `PROGRESS_INTERVAL_SECONDS >= 1`,
`EMBED_CHUNK_SIZE >= 1`, `INSERT_BATCH_SIZE` 1..5461, `EMBED_BATCH_SIZE >= 1`,
`INGEST_TARGET >= 1`, `OAI_REQUEST_TIMEOUT_SECONDS >= 1`,
`MIN_DESCRIPTION_CHARS >= 0`, non-empty `TEMP_DIR`, and a valid IANA `TZ`. The
table of every variable is in
[../README.md#configuration](../README.md#configuration).

Rate limits are per client IP:

- `RATE_LIMIT_PER_MINUTE` (default 60) — exceeded returns `429` `rate_limited`
  with `Retry-After`
  (see [docs/API.md#limits-and-timing](API.md#limits-and-timing)).
- `RATE_LIMIT_LLM_PER_MINUTE` (default 10) — exceeded returns `list_only` with
  `summary_error`, not `429`.

`<= 0` disables either limit.

CORS: no allowed origins by default (`CORS_ALLOW_ORIGINS` empty); set it to
allow a cross-origin client. Details in [docs/API.md#cors](API.md#cors).

## Troubleshooting

| Situation | Where to look |
|---|---|
| Missing collection at startup | The startup message names `CHROMA_DB_PATH` and `--all`; build the DB per [DATA.md](DATA.md) |
| Data directory not writable | The entrypoint prints the owner UID, container UID and the `chown` fix |
| `/ready` 503 | The `problems` list names which of the four checks failed |
| Model mismatch warning | Collection built with a different model; re-run `python -m ingestion --index` |
| `status=list_only` | The `meta.summary_error` message table under [Example: `list_only` (LLM failed)](API.md#example-listonly-llm-failed) |
| `429` | Per-IP request limit; respect `Retry-After` |
| Sync blocked | [Blocked incremental syncs](DATA.md#blocked-incremental-syncs) |

Pipeline-level failures (harvest, filter, index, storage) are in the
[DATA.md troubleshooting](DATA.md#troubleshooting) table.
