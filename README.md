# AISEn — AI Search Engine for Undip

Semantic search over research published at Universitas Diponegoro (Undip).

> **Status: prototype for a project demo, not a production deployment.**
> No auth. Per-IP in-process limits: 60 searches/min, 10 summaries/min
> (`RATE_LIMIT_PER_MINUTE`, `RATE_LIMIT_LLM_PER_MINUTE`); over-limit search is
> `429 rate_limited` + `Retry-After`; summary budget falls back to `list_only`.
> Search in Indonesian or English over real Undip eprints2; summaries cite `[n]`;
> an empty result is valid (`no_results` gives best score and guidance, never
> padding); default threshold `0.60`, measured on full ~47,993 records.

## Contents

- [What it is / how it works](#what-it-is--how-it-works)
- [Services / layout](#services--layout)
- [Requirements](#requirements)
- [Quick start (Docker)](#quick-start-docker)
- [Quick start (without Docker)](#quick-start-without-docker)
- [Known limitations](#known-limitations)
- [Data not in repository](#data-not-in-repository)
- [Documentation](#documentation)
- [Credits](#credits)

## What it is / how it works

Ingestion: harvest Undip eprints2 over OAI-PMH 2.0, normalize, filter, embed into
ChromaDB. FastAPI serves `GET /api/v1/journals`; a React UI (TypeScript,
Vite) searches. Detail: [`ARCHITECTURE.md`](backend/docs/ARCHITECTURE.md),
[`DATA.md`](backend/docs/DATA.md), [`API.md`](backend/docs/API.md).

## Services / layout

| Path | Role | Owner doc |
|---|---|---|
| `backend/` | FastAPI service: embedding, ChromaDB search, Gemini summary, ingestion | [`backend/README.md`](backend/README.md) |
| `frontend/` | React 19 + TypeScript + Vite UI (Tailwind 4) | [`frontend/README.md`](frontend/README.md) |

Each service runs from its own directory. Backend Compose lives in
`backend/docker/` (`-f docker/docker-compose.yml --env-file .env`). Both use
project `aisen` (network `aisen_default`); frontend Compose is in `frontend/`.

## Requirements

| Tool | Version | Needed for |
|---|---|---|
| Docker | recent, with Compose v2 | **both services** — the recommended path |
| Python | 3.11+ | backend, without Docker |
| Node.js | 20.19+ or 22.12+ | frontend, without Docker |
| Gemini API key | — | optional; without it, results come with `list_only` |
| NVIDIA GPU + driver | CUDA 12-capable card | optional; speeds up ingestion only (Docker serving stays CPU) |

## Quick start (Docker)

```powershell
cd backend
cp .env.example .env  # fresh clone has no .env; --env-file requires it
$env:APP_UID='1000'   # PowerShell; on Linux/WSL prefix APP_UID=$(id -u)
# first run only: harvests and embeds up to 1,000 records (INGEST_TARGET)
docker compose -f docker/docker-compose.yml --env-file .env --profile tools run --rm tools --all
docker compose -f docker/docker-compose.yml --env-file .env up -d --build --wait
curl.exe -s http://localhost:8000/ready
cd ..\frontend
docker compose up -d --build --wait
```

On Linux/WSL prefix the Compose commands with `APP_UID=$(id -u)` instead of
setting `$env:APP_UID`.

Do not copy `frontend/.env` for Docker: local `VITE_API_BASE_URL` defaults to
`http://localhost:8000`, which breaks same-origin `/api` proxying; `.env` is
for non-Docker dev only.

API on `http://localhost:8000`, UI on `http://localhost:3000`. Stop both with
`docker compose -f docker/docker-compose.yml --env-file .env down` in `backend/`
and `docker compose down` in `frontend/`. Do not add `-v` in `backend/` unless
you want to re-download the ~470 MB model. Detail:
[GPU](backend/README.md#gpu), [quick start](backend/README.md#quick-start-docker),
[configuration](backend/README.md#configuration), [frontend](frontend/README.md).

## Quick start (without Docker)

**Backend — `http://localhost:8000`** (`cd backend`)

```bash
pip install -r requirements.txt
cp .env.example .env       # required by --env-file
# optional: fill GEMINI_API_KEY / GEMINI_MODEL for Gemini summaries
python -m ingestion --all  # only when data/vector_db/ is missing
uvicorn service.main:app --reload --port 8000 --env-file .env
```

**Frontend — `http://localhost:5173`** (`cd frontend`): `npm ci`, `npm run dev`.

- Vite config (`VITE_*` build-time; per-checkout `frontend/.env` ignored):
  [`frontend/README.md#configuration`](frontend/README.md#configuration)

## Known limitations

- **Prototype, no auth.** Per-IP limits: 60 searches/min, 10 summaries/min
  in-process (`RATE_LIMIT_PER_MINUTE`, `RATE_LIMIT_LLM_PER_MINUTE`);
  over-limit search is `429 rate_limited` + `Retry-After`; summary budget
  falls back to `list_only` ([limits](backend/docs/API.md#limits-and-timing)).
- **Pagination stops at 100.** `page[size]`/`page[number]` exist, but
  `SEARCH_N_RESULTS` (default 100) caps the candidate pool: no offset, no
  paging past the 100th match ([API](backend/docs/API.md#pagination-and-metapagetotal)).
- **Default ingest is a 1,000-record early-page sample.** `INGEST_TARGET`
  defaults to 1,000 in OAI order; `0.60` was measured on the full
  ~47,993-record corpus ([why 0.60](backend/README.md#why-the-default-is-060)).
- **Abstracts truncate at 128 tokens** in the embedding model
  ([stage 4](backend/docs/DATA.md#stage-4--embed-and-index)).
- **Frontend/API mismatch.** UI posts old `/search` with `max_threshold`.
- **GPU ingestion is CPU-only by default.** Docker uses CPU torch; scheduled
  sync pins `EMBED_DEVICE=cpu` ([GPU](backend/README.md#gpu)).
- **Backend: one process, no lockfile or linter; scheduled sync is opt-in and
  not runtime-verified.** More: [backend](backend/README.md#known-limitations),
  [frontend](frontend/README.md#notes).

## Data not in repository

Index data (vector DB, temp, backups under `backend/data/`) is git-ignored;
a fresh clone has no index. Build via [Docker quick start](#quick-start-docker)
or without Docker; contract: [`backend/docs/DATA.md`](backend/docs/DATA.md).

## Documentation

| Document | Covers |
|---|---|
| [`backend/README.md`](backend/README.md) | configuration, threshold rationale, GPU, known limitations |
| [`backend/docs/API.md`](backend/docs/API.md) | request/response contract, statuses, errors, limits |
| [`backend/docs/DATA.md`](backend/docs/DATA.md) | Harvest via OAI-PMH 2.0, four stages, metadata contract |
| [`backend/docs/OPERATIONS.md`](backend/docs/OPERATIONS.md) | running, verifying, monitoring, recovering |
| [`backend/AGENTS.md`](backend/AGENTS.md) | backend internals and invariants |
| [`backend/docs/README.md`](backend/docs/README.md) | backend docs index and ownership |
| [`frontend/README.md`](frontend/README.md) | UI structure, configuration, notes |
| [`frontend/src/app/api/README.md`](frontend/src/app/api/README.md) | frontend HTTP client wrapper |
| [`backend/.env.example`](backend/.env.example) | every backend setting, with defaults |
| [`frontend/.env.example`](frontend/.env.example) | every frontend setting, with defaults |

## Credits

Paper metadata: Undip eprints2 via OAI-PMH 2.0
(`https://eprints2.undip.ac.id/cgi/oai2`).
Embeddings: [`paraphrase-multilingual-MiniLM-L12-v2`](https://huggingface.co/sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2).
Summaries: Google Gemini.
