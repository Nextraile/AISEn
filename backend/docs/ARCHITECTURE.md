# Backend architecture

This page is the module map for a backend maintainer: what depends on what, which seams cross between `ingestion/`, `service/`, and `common/`, and what has to change together when one side of a seam moves. The one rule it exists to protect: `service/` never imports `ingestion/`. Configuration defaults, commands, and troubleshooting live in [backend/README.md](../README.md); the agent-facing constraints live in [backend/AGENTS.md](../AGENTS.md).

## Dependency rule

```mermaid
graph LR
    service --> common
    ingestion --> common
    ingestion -->|"ingestion/index/query.py -> service.search.ranking.rank_results"| service
```

`service/` imports `common/` and `ingestion/` imports `common/`; `common/` imports neither of the other two (it depends only on its own modules such as `common.config.SETTINGS` and `common/bookkeeping`). There is exactly one cross edge between the two top-level areas: `ingestion/index/query.py:8` imports `service.search.ranking.rank_results`, defined at `service/search/ranking.py:34` and called from `service/main.py:350` and `ingestion/index/query.py:57`. That edge exists so `--query` scores with the same function the API uses. There is no `service/` → `ingestion/` edge; the serving image does not ship `ingestion/` and must not gain one.

## Seams

Three shapes are written on one side and read on another. Neither side is complete without the other; a change to one half is a change to the seam.

### Metadata shape

`ingestion/index/ids.py::_index_payload` (line 36) owns the Chroma metadata payload; it is called by `build.py:109` and `upsert.py:138`. The read side is `service/search/ranking.py::metadata_text` (line 22), which tolerates a missing key or `metadata=None` and returns `""`. `service/jsonapi/resources.py:8` imports `metadata_text` and reads the `oai_identifier` (:15) and `url` (:21) fields to resolve a resource id. What must change together: adding, renaming, or dropping a metadata key in `_index_payload` requires the matching read in `metadata_text` and `resources.py` in the same change.

### Collection health

`service/search/readiness.py::check_collection` (line 27) is the one set of health rules. It is called at startup from `service/main.py:139` (`_open_collection`), reached from `lifespan:192` → `_open_collection:195`, and it is called again by the `/ready` route at `service/main.py:265`. What must change together: the startup-refusal path and the `/ready` probe share one function, so a new health rule is added inside `check_collection` and never in either caller.

### Settings

`common/config.py::SETTINGS` (line 278, `Settings.from_env()`) is the single configuration object. `ingestion/support/settings.py::get` reads it through `_current = SETTINGS` (line 7). `GEMINI_API_KEY` and `GEMINI_MODEL` are deliberately not part of it: they are read per call with `os.getenv` at `service/search/gemini.py:19-20` and `service/main.py:181-182,296`. `common/device.py::resolve_device` (line 30) is the one device resolver; `service/main.py:167` (`_load_model`) calls it directly and `ingestion/index/chroma.py:12` re-exports it for the ingestion paths (`build.py:235`, `upsert.py:260`, `query.py:31`). What must change together: a new setting is added to `Settings` in `common/config.py` and nowhere else; a change to device resolution is made in `common/device.py`, which both callers read.

## Package map

### `service/`

| Module | Responsibility | Key symbols |
|---|---|---|
| `service/main.py` | FastAPI app: lifespan, endpoints, model and collection loading | `APP_VERSION`, `lifespan`, `health`, `ready`, `journals`, `_open_collection`, `_load_model` |
| `service/middleware.py` | request-id middleware, catch-all 500, media-type errors | `request_context`, `unhandled_exception`, `media_type_error` |
| `service/openapi.py` | custom OpenAPI document | `_custom_openapi` |
| `service/bookkeeping.py` | reads run history and the blocked-sync marker for `/ready` | `resolve_paths`, `_last_ingest`, `_last_oai_sync_failure` |
| `service/schemas.py` | response models | `JournalsDocument`, `JSONAPIErrorResponse`, `HealthResponse`, `ReadyResponse`, resource/meta models |
| `service/examples.py` | OpenAPI examples | `JOURNAL_ERRORS`, `_example`, `_error_example` |
| `service/jsonapi/errors.py` | JSON:API error envelope | `JSONAPI_MEDIA_TYPE`, `error_response`, `journal_query_error` |
| `service/jsonapi/media.py` | media-type negotiation | `MediaTypeError`, `check_media_types`, `media_error` |
| `service/jsonapi/params.py` | query-parameter binding | `JournalParams`, `bind_journals_params` |
| `service/jsonapi/resources.py` | resource id and links | `journal_id`, `journal_links` |
| `service/search/ranking.py` | scoring and ranking | `SearchResult`, `metadata_text`, `rank_results` |
| `service/search/prompt.py` | prompt build and citation handling | `LLMError`, `SummaryError`, `Summary`, `build_prompt`, `sanitize_citations` |
| `service/search/gemini.py` | Gemini summary call | `GeminiSummary`, `summarize_with_llm` |
| `service/search/hints.py` | no-results guidance and summary assembly | `GUIDANCE`, `_no_results_hints`, `_summarize` |
| `service/search/ratelimit.py` | per-IP rate limiter | `SlidingWindowLimiter` |
| `service/search/readiness.py` | collection health rules | `CollectionHealth`, `check_collection` |
| `service/watch/probe.py` | `/ready` probe | `probe`, `_env_seconds`, `_decode_body` |
| `service/watch/notify.py` | webhook alerts | `notify`, `_log` |
| `service/watch/loop.py` | poll loop | `main`, `_observe_sync_failure`, `_failure_signature` |
| `service/watch/__main__.py` | entry point | dispatches `from .loop import main` |

### `ingestion/`

| Module | Responsibility | Key symbols |
|---|---|---|
| `ingestion/cli/parser.py` | argument parser | `build_parser`, `_sync_json_path`, `_sync_db_path` |
| `ingestion/cli/main.py` | stage sequencing and run correlation | `main`, `_with_run_id` |
| `ingestion/harvest/stage.py` | OAI-PMH harvest | `harvest` |
| `ingestion/harvest/records.py` | record construction and dublin-core mapping | `_harvested_record`, `_dublin_core`, `_harvested_lines` |
| `ingestion/harvest/xml.py` | OAI response cursor, count, hash | `_page_cursor`, `_page_record_count`, `_page_sha256` |
| `ingestion/harvest/client.py` | OAI client wrapper and retries | `OAIRecordError`, `_RepairingClient`, `_default_records` |
| `ingestion/harvest/page_state.py` | harvest checkpoint state | `_resume_snapshot`, `_state_payload`, `_merge_dropped` |
| `ingestion/normalize/stage.py` | normalize stage | `normalize` |
| `ingestion/normalize/rules.py` | text normalization rules | `NORMALIZATION_VERSION`, `_normalize_text`, `_abstract_state`, `_word_count`, `_first_http_url` |
| `ingestion/normalize/audit.py` | keyword-layout audit | `audit_keyword_layouts` |
| `ingestion/filter/ladder.py` | filter rules and reasons | `FILTER_LADDER_VERSION`, `FILTER_REASONS`, `_filter_reason` |
| `ingestion/filter/version.py` | filter version and payload | `filter_version`, `_filter_payload` |
| `ingestion/filter/stage.py` | filter stage | `filter_records` |
| `ingestion/filter/status.py` | per-stage status | `filter_status` |
| `ingestion/filter/verify.py` | output verification | `verify_outputs` |
| `ingestion/index/ids.py` | stable ids and metadata payload | `INDEX_ID_SCHEME`, `_record_id`, `_index_payload`, `_corpus_fingerprint` |
| `ingestion/index/state.py` | resume state and collection metadata | `_load_index_state`, `_write_index_state`, `_existing_collection`, `_refined_filter_version` |
| `ingestion/index/backup.py` | pre-build backup and space check | `_backup_before_build`, `_verify_backup`, `_require_free_space` |
| `ingestion/index/vectors.py` | chunked embedding and vector cache | `_encode_in_chunks`, `_append_vectors`, `_cached_vectors` |
| `ingestion/index/build.py` | full build | `build_index` |
| `ingestion/index/upsert.py` | incremental upsert | `upsert_index` |
| `ingestion/index/delete.py` | record deletion | `delete_index_records` |
| `ingestion/index/query.py` | query demo (only caller of the service ranking) | `query_demo` |
| `ingestion/index/chroma.py` | chroma and device re-exports | `chromadb`, `resolve_device` |
| `ingestion/sync/datestamps.py` | OAI datestamp parsing | `_parse_oai_datestamp`, `_format_oai_datestamp`, `_granularity_unit`, `_latest_datestamp` |
| `ingestion/sync/state.py` | sync checkpoint and failure marker | `_validate_sync_paths`, `_write_sync_failure`, `_clear_sync_failure`, `reset_incremental_sync_state`, `_resolve_from` |
| `ingestion/sync/stage.py` | incremental harvest | `incremental_harvest` |
| `ingestion/support/paths.py` | path resolution | `PipelinePaths`, `pipeline_paths`, `harvest_paths`, `sync_state_path`, `sync_pending_path`, `sync_failure_path`, `history_path`, `run_marker_path`, `index_state_path` |
| `ingestion/support/settings.py` | access to the shared `SETTINGS` object | `get` |
| `ingestion/support/locking.py` | single-writer lock | `IngestLocked`, `ingest_lock` |
| `ingestion/support/durable.py` | durable file writes | `_atomic_write`, `_fsync_directory` |
| `ingestion/journal.py` | harvest journal snapshot | `_load_harvest_state`, `_read_harvested` |
| `ingestion/reporting.py` | run progress and history entry | `ProgressReporter`, `begin_run`, `set_run_stage`, `mark_run_failed`, `preserve_failed_run_marker`, `finish_run`, `_write_run_summary` |
| `ingestion/seed_from_export.py` | collection from exported records | `seed`, `build_parser`, `main` |

### `common/`

| Module | Responsibility | Key symbols |
|---|---|---|
| `common/config.py` | settings dataclass and the one `SETTINGS` instance | `Settings`, `SETTINGS` |
| `common/log.py` | structured text/JSON logging and run-id context | `EVENT_NAMES`, `new_run_id`, `set_run_id`, `reset_run_id`, `RunIdFilter`, `configure_logging`, `TextFormatter`, `JsonFormatter` |
| `common/device.py` | device resolution | `resolve_device` |
| `common/model_window.py` | effective-window/ceiling pair | `model_windows` |
| `common/bookkeeping.py` | bookkeeping filenames | `history_path`, `run_marker_path`, `sync_failure_path` |

## Event names

`common/log.py:21` holds `EVENT_NAMES`, a closed registry of 75 event tokens. Every application log call must use a token from it. The guard test `tests/ingestion/cli/test_main.py:571 test_application_event_literals_are_registered` walks every `*.py`, collects event dict literals, and asserts none carries an unregistered event, so adding a new event token to the registry and using it in code is one change. `run_id` is generated by `new_run_id` (`common/log.py:103`), set and reset by `set_run_id` (:108) and `reset_run_id` (:113), carried on every record by `RunIdFilter` (:118), wired into ingestion by `ingestion/cli/main.py:60` (`_with_run_id`), and persisted to `history.json` by `ingestion/reporting.py`. The full logging contract is in the Observability section of [backend/README.md](../README.md#observability).

## Test layout

`tests/` mirrors the package tree: `tests/common/`, `tests/service/`, `tests/service/jsonapi/`, `tests/service/search/`, `tests/service/watch/`, and `tests/ingestion/{,cli,filter,harvest,index,normalize,support,sync}/`. The one exception is `tests/support/`, which has no source counterpart (`backend/support` does not exist): it holds shared fakes and helpers — `fakes.py`, `service_fakes.py`, `index_fakes.py`, `filter_fixtures.py`, `sync_fakes.py`, `subprocess_env.py`. `tests/conftest.py` defines the shared fixtures `make_api_client` (:35) and `ingest_settings` (:56) plus the classes `_FakeModel` and `_FakeCollection`. See [TESTING.md](TESTING.md) for how the suite is run and what each fixture is for.
