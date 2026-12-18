# Backend documentation

Where each document lives, who it is for, and which file's code it must match.

## Read by role

| If you are… | Start here |
|---|---|
| Running or deploying the backend | [backend/README.md](../README.md#quick-start-local) |
| Calling the API from a client | [API.md](API.md) |
| Building or repairing the data pipeline | [DATA.md](DATA.md) |
| Changing backend code | [ARCHITECTURE.md](ARCHITECTURE.md), [TESTING.md](TESTING.md), [CONTRIBUTING.md](CONTRIBUTING.md) |
| Operating backend | [OPERATIONS.md](OPERATIONS.md) |
| Working as an AI agent | [backend/AGENTS.md](../AGENTS.md) |

## Rule: one fact, one home

- `../AGENTS.md` — the constraints an agent needs loaded before acting.
- `../README.md` — operator and run facts: commands, configuration, sizing, observability, troubleshooting.
- `docs/` — maintainer detail: contracts, seams, how to extend.
- Source docstrings — a pointer to the owning page, not the contract text.

A fact is stated in one place and linked from anywhere else. When the code and a document disagree, the code wins and the document is corrected.

## Ownership — what each document must match

| Document | Must match |
|---|---|
| [../README.md](../README.md) | `common/config.py` defaults, `docker/docker-compose.yml`, `.env.example` |
| [API.md](API.md) | `service/main.py`, `service/jsonapi/`, `service/search/`, `service/middleware.py` |
| [DATA.md](DATA.md) | `ingestion/`, `ingestion/index/ids.py` metadata shape, `common/bookkeeping.py` |
| [../AGENTS.md](../AGENTS.md) | the import rule and the invariants across `common/`, `service/`, `ingestion/` |
| [ARCHITECTURE.md](ARCHITECTURE.md) | the import graph (`service/` never imports `ingestion/`) |
| [TESTING.md](TESTING.md) | `backend/tests/`, `backend/pyproject.toml`, `.github/workflows/tests.yml` |
| [CONTRIBUTING.md](CONTRIBUTING.md) | `ingestion/cli/`, `service/main.py`, `service/jsonapi/`, `service/schemas.py` |
