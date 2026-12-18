# Contributing to the backend

This page covers the sequence a backend maintainer follows when changing code: where each kind of change belongs and which files move together. Where the documents live is in [docs/README.md](README.md).

## Before you change anything

- Read [backend/AGENTS.md](../AGENTS.md) — the constraints that apply to every backend change.
- Check the dependency rule in [ARCHITECTURE.md](ARCHITECTURE.md#dependency-rule): `service/` never imports `ingestion/`, and the only cross edge is `ingestion/index/query.py` → `service.search.ranking.rank_results`.
- Run the suite once to know your baseline:

  ```bash
  cd backend && pytest -q
  ```

## Adding a pipeline stage

A stage is a package under `ingestion/` with a `stage.py` entry function, a CLI flag, and a dispatch branch. The four existing stages are the pattern:

| Flag | Entry |
|---|---|
| `--harvest` | `ingestion/harvest/stage.py::harvest` |
| `--normalize` | `ingestion/normalize/stage.py::normalize` |
| `--filter` | `ingestion/filter/stage.py::filter_records` |
| `--index` | `ingestion/index/build.py::build_index` |

1. Create `ingestion/<stage>/stage.py` with the entry function. It takes its inputs as arguments and returns counts the CLI can log; it does not parse CLI flags itself.
2. Declare the flag in `ingestion/cli/parser.py::build_parser`.
3. Wire the flag in `ingestion/cli/main.py::main`: add the operation flag to the "choose one of" check and the validation block (lines 80-93) and add the stage name to the dispatch expression (lines 107-123). A flag that cannot be combined with another goes in the same validation block as `--status` and `--sync`.
4. Write artifacts under `TEMP_DIR` through `ingestion/support/paths.py`, not with hand-built paths. `pipeline_paths()` names the four-stage artifacts; add a path function there for a new artifact.
5. Add any new progress/event token to `EVENT_NAMES` in `common/log.py`. The guard test `tests/ingestion/cli/test_main.py::test_application_event_literals_are_registered` (line 571) fails on any event literal missing from the registry, so the registry entry and the log call are one change.
6. Add the test under `tests/ingestion/<stage>/` — the test path mirrors the module path, see [TESTING.md](TESTING.md).
7. Update [DATA.md](DATA.md) and the stage's family docs (the harvest, normalize, filter, and index sections), since `DATA.md` owns the artifact contract.

## Changing the API

The search endpoint is `@app.get("/api/v1/journals")` at `service/main.py:305`. One change touches these files in order:

1. `service/main.py` — the route body.
2. `service/jsonapi/params.py` — parameter binding in `JournalParams` and `bind_journals_params`. The model reads the raw query string because FastAPI binds a `BaseModel` as a body model and drops the field aliases.
3. `service/schemas.py` — the response model for the changed member. The module imports only `typing` and `pydantic`.
4. `service/examples.py` — the OpenAPI example payload. Examples are built through the response models, so a renamed or removed field fails at import instead of going stale.
5. `service/openapi.py` — `_custom_openapi` references the models and examples by name; update it when a route, parameter, or response shape changes.
6. `docs/API.md` — the wire contract, which is owned by the code it describes.
7. `tests/service/` — the endpoint test.

When a response field comes from Chroma metadata, the seam is two-sided: the write side is `ingestion/index/ids.py::_index_payload` and the read side is `service/search/ranking.py::metadata_text` (plus `service/jsonapi/resources.py` for `oai_identifier` and `url`). Change both together; see [ARCHITECTURE.md](ARCHITECTURE.md#metadata-shape).

## Adding or moving a module

- The test path mirrors the module path: `backend/<path>/<name>.py` gets `backend/tests/<path>/test_<name>.py`. The one exception is `tests/support/`, which holds shared fakes and has no source counterpart.
- Respect the import rule in [ARCHITECTURE.md](ARCHITECTURE.md#dependency-rule). A new module under `service/` must not import `ingestion/`; a new module under `common/` must not import either.
- Add the module to the package map in [ARCHITECTURE.md](ARCHITECTURE.md#package-map).
- A module docstring may point at the page that owns its contract; do not copy the contract text into the docstring.

## Commits and branches

- One concern per commit. Plain ASCII subject; no body needed.
- Do not force-push a shared branch.
- Line endings are LF, enforced by `.gitattributes` (`* text=auto eol=lf`). Do not commit CRLF.
- Never commit `backend/.env`, `backend/data/` (except the tracked `data/.gitkeep`), `frontend/.env`, `node_modules/`, or `dist/`.

## Checks

Run the suite from `backend/`:

```bash
cd backend && pytest -q
```

CI runs the same suite in `backend/` as `python -m pytest -q` (`.github/workflows/tests.yml`). No linter, formatter, or typechecker is configured — `pytest` is the only configured tool. See [TESTING.md](TESTING.md) for the fixtures and how the suite is run.
