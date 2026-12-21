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

`--env-file` is required; see [Quick start (local)](../README.md#quick-start-local).

Under Docker:

```bash
APP_UID=$(id -u) docker compose -f docker/docker-compose.yml --env-file .env up -d --build --wait
```

`--env-file` is required here too; see [Quick start (Docker)](../README.md#quick-start-docker).

The entrypoint guard checks `CHROMA_DB_PATH` and its parent directory and exits
1 on mismatch; the message, UID report and `chown` fix are in
[Quick start (Docker)](../README.md#quick-start-docker) and
[Troubleshooting](../README.md#troubleshooting).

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

Readiness fields and the `503` conditions are in
[API.md](API.md#get-ready). The four problem strings are:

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

A failed ingest does not fail readiness: see
[GET /ready](API.md#get-ready).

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

`--upsert` writes in place, so stop the API first. The guard rules
(`filter_version` refusal, 10% mass-delete, `--allow-mass-delete`) are in
[DATA.md](DATA.md#--upsert-re-embed-metadata-only-and-delete).

Incremental changes from the OAI feed:

```bash
python -m ingestion --sync
```

`--sync` applies OAI-PMH updates and deletion headers, a checkpoint and pending
journal shared under `TEMP_DIR`. It refuses `--json` and `--db` overrides; see
[Blocked incremental syncs](DATA.md#blocked-incremental-syncs).

Other flags: `--query TEXT` shares the API ranking
([ARCHITECTURE.md](ARCHITECTURE.md#dependency-rule)) and prints `[rank] score
title`; `--status` prints per-stage counts and hashes; `--fresh` discards resume
state; `--full` with `--sync` refetches the whole repository.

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
[What `TEMP_DIR` relocates](DATA.md#what-temp_dir-relocates). A failed run
appends no history entry.

## Scheduled sync (opt-in)

The opt-in `scheduled` profile, image build/rebuild, schedule, CPU-only, logs,
stop and Docker-socket caution are in
[Enabling the Ofelia schedule](../README.md#enabling-the-ofelia-schedule-opt-in).

## Configuration guardrails

`Settings.validate()` rejects invalid configuration at import; full rule list in
[../README.md#invariants--settingsvalidate-rejects-these-at-startup](../README.md#invariants--settingsvalidate-rejects-these-at-startup).

Rate limits are per client IP; values and defaults are in
[../README.md#configuration](../README.md#configuration), responses in
[API.md#errors](API.md#errors) and
[API.md#limits-and-timing](API.md#limits-and-timing).

CORS: no allowed origins by default (`CORS_ALLOW_ORIGINS` empty); set it to
allow a cross-origin client. Details in [docs/API.md#cors](API.md#cors).

## Troubleshooting

| Situation | Where to look |
|---|---|
| Missing collection at startup | The startup message names `CHROMA_DB_PATH` and `--all`; build the DB per [DATA.md](DATA.md) |
| Data directory not writable | The entrypoint prints the owner UID, container UID and the `chown` fix |
| `/ready` 503 | The `problems` list names which of the four checks failed |
| Model mismatch warning | Collection built with a different model; re-run `python -m ingestion --index` |
| `status=list_only` | The `meta.summary_error` message table under [Example: `list_only` (LLM failed)](API.md#example-list_only-llm-failed) |
| `429` | Per-IP request limit; respect `Retry-After` |
| Sync blocked | [Blocked incremental syncs](DATA.md#blocked-incremental-syncs) |

Pipeline-level failures (harvest, filter, index, storage) are in the
[DATA.md troubleshooting](DATA.md#troubleshooting) table.
