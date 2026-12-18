# Testing

This page is for the backend maintainer: how to run the backend test suite and where the shared fakes and fixtures live. It covers the commands, the layout rule, the shared test support in `tests/support/`, subprocess tests, timing, and the environment overrides tests rely on. The architecture and package map are in [ARCHITECTURE.md](ARCHITECTURE.md); configuration defaults and operator commands are in [backend/README.md](../README.md).

## Running suite

Run from `backend/`, the directory the suite assumes as its working directory:

```bash
cd backend && pytest -q
```

One file:

```bash
pytest tests/service/search/test_ratelimit.py -q
```

One test in that file:

```bash
pytest "tests/service/search/test_ratelimit.py::test_name" -q
```

`pyproject.toml` sets `[tool.pytest.ini_options] pythonpath = ["."]` and `testpaths = ["tests"]`, with no `addopts`. The `pythonpath` entry is what lets test modules import top-level `common`, `service`, and `ingestion` names, because the run puts the backend root on `sys.path`.

CI runs the same suite from `backend/` as `python -m pytest -q` (`.github/workflows/tests.yml`, job `pytest (python 3.11)`, on `pull_request` and on `push` to `main`). It installs `pip install -r backend/requirements.txt -r backend/requirements-dev.txt`; `backend/requirements-dev.txt` is `-r requirements.txt` plus `pytest` and `httpx`.

No network access or model download is needed. `sentence_transformers` is stubbed through `sys.modules` in tests, `sickle` is monkeypatched in the harvest tests, no `httpx` request goes out, and `TestClient` drives the ASGI app in-process.

## Layout

`tests/` mirrors the package tree: `tests/common/`, `tests/service/`, `tests/service/jsonapi/`, `tests/service/search/`, `tests/service/watch/`, and `tests/ingestion/{,cli,filter,harvest,index,normalize,support,sync}/`. The one exception is `tests/support/`, which has no source counterpart (`backend/support` does not exist): it holds the shared fakes and helpers — `fakes.py`, `service_fakes.py`, `index_fakes.py`, `filter_fixtures.py`, `sync_fakes.py`, `subprocess_env.py`. `tests/conftest.py` defines the shared fixtures `make_api_client` (:35) and `ingest_settings` (:56) plus the classes `_FakeModel` and `_FakeCollection`; each file is detailed below.

The suite is 54 `test_*.py` files with 445 `def test_` functions under `backend/tests/`.

## Shared fakes and fixtures

### `tests/conftest.py`

| Symbol | Provides | Who uses |
|---|---|---|
| `_FakeModel` (:6) | `encode(text)` → `np.array([1.0, 0.0])` | `make_api_client` |
| `_FakeCollection` (:11) | `metadata {"hnsw:space": "cosine"}`, `__init__(distances)`, `query`, `count` | `make_api_client` |
| `make_api_client` (:35) | Factory building a `TestClient` with fake state and sandboxed paths. Patches `app.BOOKKEEPING_DIR`, `HISTORY_PATH`, `OAI_SYNC_FAILURE_PATH`, sets `app.app.state.model`, `collection`, `summarize`, returns `TestClient(app.app)`. Docstring: "Return factory building TestClient fake state and sandboxed paths." | 2 test files: `service/test_examples.py`, `service/test_openapi.py` |
| `ingest_settings` (:56) | Docstring: "Redirect ingestion at sandbox: replace active Settings object." Calls `dataclasses.replace(ingestion_settings.get(), **overrides)` and `monkeypatch.setattr(ingestion_settings, "_current", current)` | 10 test files |

### `tests/support/fakes.py`

| Symbol | Provides | Who uses |
|---|---|---|
| `FakeRecord` (:4) | Fake harvest record | 6 harvest/sync test files |
| `make_metadata` (:22) | Builds a metadata dict | 6 harvest/sync test files |
| `write_documents` (:34) | Writes harvested documents to a path | 6 harvest/sync test files |

### `tests/support/service_fakes.py`

Docstring: "Fakes shared service tests build FastAPI client."

| Symbol | Provides | Who uses |
|---|---|---|
| `FakeModel` (:11) | Fake embedding model | 10 test files |
| `FakeCollection` (:15) | Fake Chroma collection | 10 test files |
| `make_client` (:43) | Builds a `TestClient` with the fakes; resets `app._request_limiter` and `app._llm_limiter` | 10 test files |
| `_no_history` (:56) | Autouse fixture | service tests |
| `_write_sync_failure_marker` (:66) | Writes the sync failure marker | service tests |

`make_client` builds `TestClient(app.app)` without the `with` statement, so the lifespan never runs; the components are replaced with the fakes instead. The file comment at :44-45 states this.

### `tests/support/index_fakes.py`

Docstring: "Fakes shared by `ingestion/index/` tests."

| Symbol | Provides | Who uses |
|---|---|---|
| `FakeModel` (:27) | Fake embedding model | 9 test files |
| `FakeCollection` (:32) | Fake Chroma collection | `ingestion/index/` tests |
| `FakeClient` (:99) | Fake Chroma client | `ingestion/index/` tests |
| `CountingCollection` (:145) | Collection counting calls | `ingestion/index/` tests |
| `CountingClient` (:149) | Client counting calls | `ingestion/index/` tests |
| `CountingModel` (:216) | Model counting calls | `ingestion/index/` tests |
| `RecordingModel` (:225) | Model recording inputs | `ingestion/index/` tests |
| `_refined`, `_write_json`, `_filtered_collection` | Helpers | `ingestion/index/` tests |

### `tests/support/filter_fixtures.py`

Docstring: "Shared fixtures stage 2/3 filter tests."

| Symbol | Provides | Who uses |
|---|---|---|
| `FILTER_VERSION` (:10) | Filter version constant | 5 test files |
| `normalized_record` (:13) | A normalized record | 5 test files |
| `write_normalized` (:50) | Writes normalized records | 5 test files |
| `run_filter` (:76) | Runs the filter stage | 5 test files |
| `read_verdicts` (:81) | Reads filter verdicts | 5 test files |
| `read_refined` (:90) | Reads refined records | 5 test files |

### `tests/support/sync_fakes.py`

Docstring: "Fakes shared `ingestion/sync/` tests."

| Symbol | Provides | Who uses |
|---|---|---|
| `FakeSyncRecord` (:9) | Fake sync record | 3 test files |
| `FakeIdentify` (:20) | Fake `Identify` response | 3 test files |
| `FakeSyncClient` (:32) | Fake sync client | 3 test files |
| `_seed_record` (:46), `seed_harvested` (:62), `read_harvested` (:70) | Helpers seeding and reading harvested data | 3 test files |

### `tests/support/subprocess_env.py`

Docstring: child-process runner; sets `cwd` and `PYTHONPATH` to the backend root because `python -c` does not put the working directory on `sys.path`.

| Symbol | Provides | Who uses |
|---|---|---|
| `BACKEND_ROOT` (:15), `backend_root` (:18), `run_python(*args, timeout=None)` (:23) | Runs a child `python` with the backend root as `cwd` and on `PYTHONPATH` | `ingestion/cli/test_main.py`, `ingestion/support/test_durable.py`, `ingestion/test_seed_from_export.py` |

Two fake sets exist for service tests, and they are not interchangeable. `tests/conftest.py` (`make_api_client`, `_FakeModel`, `_FakeCollection`) serves the two OpenAPI and examples test files; `tests/support/service_fakes.py` (`make_client`, `FakeModel`, `FakeCollection`) serves everything else. The consumers differ, which is why both exist.

## Subprocess tests

Tests that spawn a child `python` use `subprocess_env.run_python`. The helper exists because both `cwd` and `PYTHONPATH` must point at `backend/`: `python -c` does not put the working directory on `sys.path` the way `python -m` does, and the tests moved into nested packages (`tests/ingestion/...`) no longer sat at `backend/` to resolve imports relative to their own file. One helper keeps the call sites from drifting apart.

The three users are `ingestion/cli/test_main.py`, `ingestion/support/test_durable.py`, and `ingestion/test_seed_from_export.py`.

## Timing

There is no `time.sleep` in `backend/tests/`. One test patches `client.time.sleep` to record delays. Where a test needs a wait, it injects one that sleeps.

## Environment overrides

Tests set environment variables with `monkeypatch.setenv`. The names in use are `RATE_LIMIT_*`, `GEMINI_*`, `THRESHOLD_*`, `SEARCH_N_RESULTS`, `TEMP_DIR`, `WATCH_INTERVAL_SECONDS`, `LLM_TIMEOUT_SECONDS`, `CHROMA_DB_PATH`, and `CORS_ALLOW_ORIGINS`.

Ingestion tests sandbox through the `ingest_settings` fixture instead: `monkeypatch.setattr(ingestion_settings, "_current", ...)` swaps the active `Settings` object.
