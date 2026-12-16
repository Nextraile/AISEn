"""Single ingestion path for the Undip semantic search index.

Harvests OAI-PMH records from the Undip eprints repository into the stage-1
artifact (`TEMP_DIR/harvested.jsonl`, raw Dublin Core) and builds the Chroma
collection the API serves.

Run from `backend/` so the relative paths and the package imports resolve:

    python -m ingestion.ingest --all
    python -m ingestion.ingest --harvest --target 1000
    python -m ingestion.ingest --harvest --target 48000   # resumes, tops up
    python -m ingestion.ingest --harvest --fresh          # discards resume state
    python -m ingestion.ingest --index
    python -m ingestion.ingest --sync
    python -m ingestion.ingest --query "analisis kualitas air sungai"

The API and this script read the same `Settings` object (see `common/config.py`),
so stored vectors and query vectors cannot drift apart on the model, the database
path, or the collection name. Environment defaults are listed in `.env.example`;
the CLI flags below still win over them.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from functools import wraps
import json
import logging
import sys
import time
from pathlib import Path
from typing import Sequence

# `chromadb` and `resolve_device` are re-exported for the tests, which patch
# `ingest.chromadb.PersistentClient` and `ingest.resolve_device`; the moved index
# code resolves both through this module. Do not remove them as unused.
import chromadb
from common.log import configure_logging, new_run_id, reset_run_id, set_run_id
from common.device import resolve_device
from .support import settings
from .harvest.client import OAIRecordError
from .harvest.page_state import _resume_snapshot
from .harvest.stage import harvest
from .index import build_index, delete_index_records, query_demo, upsert_index
from .support.locking import IngestLocked, ingest_lock
from .support.paths import pipeline_paths
from .pipeline import filter_records, filter_status, normalize
from .reporting import (
    _utc_now, _format_duration, _write_run_summary,
    begin_run, set_run_stage, preserve_failed_run_marker, finish_run,
)
from .sync.stage import incremental_harvest
from .sync.state import (
    _validate_sync_paths, _write_sync_failure, _clear_sync_failure,
    reset_incremental_sync_state,
)

log = logging.getLogger("aisen.ingest")


def _sync_json_path(json_path: str | None) -> Path:
    """The corpus `--sync` will read: its `--json`, or the configured corpus."""
    return Path(json_path) if json_path is not None else Path(settings.get().ingest_json_path)


def _sync_db_path(db_path: str | None) -> Path:
    return Path(db_path) if db_path is not None else Path(settings.get().db_path)


# ---- CLI -------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    s = settings.get()
    parser = argparse.ArgumentParser(
        description=(
            "Harvest eprints, build or incrementally update the Chroma index, "
            "or run a sample query. Run from backend/."
        )
    )
    parser.add_argument("--harvest", action="store_true", help="harvest OAI-PMH into TEMP_DIR/harvested.jsonl")
    parser.add_argument(
        "--normalize",
        action="store_true",
        help="normalize TEMP_DIR/harvested.jsonl into TEMP_DIR/normalized.jsonl",
    )
    parser.add_argument(
        "--filter",
        action="store_true",
        help="apply the filter ladder to TEMP_DIR/normalized.jsonl",
    )
    parser.add_argument("--index", action="store_true", help="build or resume the Chroma index")
    parser.add_argument(
        "--upsert",
        action="store_true",
        help="update only changed records in an existing stable-ID Chroma index",
    )
    parser.add_argument(
        "--sync",
        action="store_true",
        help="append OAI changes to TEMP_DIR/harvested.jsonl and advance the sync watermark",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help=(
            "run the whole pipeline: harvest, then normalize, filter and index"
        ),
    )
    parser.add_argument("--query", metavar="TEXT", help="run a query against the index")
    parser.add_argument(
        "--status",
        action="store_true",
        help="print per-stage counts and hashes of the pipeline artifacts",
    )
    parser.add_argument(
        "--target",
        type=int,
        default=s.ingest_target,
        help="number of valid records to collect",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help=(
            "cap records processed by --normalize (smoke runs); a limited run "
            "writes no normalize manifest"
        ),
    )
    parser.add_argument(
        "--progress-interval-seconds",
        type=int,
        default=s.progress_interval_seconds,
        help="minimum seconds between harvest progress lines",
    )
    parser.add_argument(
        "--embed-chunk-size",
        type=int,
        default=s.embed_chunk_size,
        help="embed and log in chunks of this many documents",
    )
    parser.add_argument(
        "--endpoint", default=s.oai_endpoint, help="OAI-PMH endpoint URL"
    )
    parser.add_argument(
        "--json",
        default=None,
        help=(
            "path of the refined corpus (default: the filter's refined.json in "
            "TEMP_DIR)"
        ),
    )
    parser.add_argument(
        "--db", default=s.db_path, help="path of the Chroma directory"
    )
    parser.add_argument(
        "--min-similarity",
        type=float,
        default=s.threshold_default,
        help="minimum similarity for --query",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help=(
            "throw away the resume state in TEMP_DIR and start over "
            "(without it, --harvest resumes and tops up to --target)"
        ),
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help=(
            "with --sync: refetch the whole repository, replace "
            "harvested.jsonl, and renumber receipt_index from 0"
        ),
    )
    parser.add_argument(
        "--allow-mass-delete",
        action="store_true",
        help=(
            "with --upsert: permit deleting more than 10%% of the collection. "
            "Without it, an upsert whose deletion set is larger is refused and "
            "the collection is left untouched"
        ),
    )
    return parser


def _with_run_id(function):
    """Give one CLI invocation a run ID and always restore its context."""
    @wraps(function)
    def wrapped(argv: Sequence[str] | None = None) -> int:
        run_id = new_run_id()
        token = set_run_id(run_id)
        try:
            return function(argv, _run_id=run_id)
        finally:
            reset_run_id(token)

    return wrapped


@_with_run_id
def main(argv: Sequence[str] | None = None, *, _run_id: str) -> int:
    configure_logging("aisen.ingest")
    parser = build_parser()
    args = parser.parse_args(argv)

    if not (args.harvest or args.normalize or args.filter or args.index or args.upsert or args.sync or args.all or args.query or args.status):
        parser.error("choose one of --harvest, --normalize, --filter, --index, --upsert, --sync, --all, --query, --status")

    if args.status and (args.harvest or args.normalize or args.filter or args.index or args.upsert or args.sync or args.all or args.query):
        parser.error("--status cannot be combined with other operation flags")

    if args.sync and (args.harvest or args.normalize or args.filter or args.index or args.upsert or args.all or args.query):
        parser.error("--sync cannot be combined with other operation flags")

    if args.full and not args.sync:
        parser.error("--full requires --sync")

    if args.limit is not None and not (args.normalize or args.all):
        parser.error("--limit requires --normalize or --all")

    started_at = _utc_now()
    started = time.monotonic()

    if args.status:
        # Read-only: no lock, no run marker, no history entry. It reports what
        # the artifacts on disk say, not what a run did.
        print(json.dumps(filter_status(), ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    stage_started = started
    stage_durations: dict[str, float] = {}
    counts: dict[str, object] = {}
    stage = (
        "harvest"
        if (args.all or args.harvest)
        else (
            "normalize"
            if args.normalize
            else (
                "filter"
                if args.filter
                else (
                    "index"
                    if args.index
                    else ("upsert" if args.upsert else ("sync" if args.sync else "query"))
                )
            )
        )
    )
    # What this run inherited, so a history entry for a 500-record run that
    # started at 200 is explainable instead of looking like a shrunk corpus.
    resume_from: dict | None = None
    run_id = _run_id

    def elapsed() -> float:
        return time.monotonic() - started

    def finish_stage(name: str) -> float:
        duration = time.monotonic() - stage_started
        stage_durations[name] = duration
        return duration

    @contextmanager
    def tracked_ingest_lock():
        with ingest_lock():
            begin_run(started_at=started_at, stage=stage, run_id=run_id)
            with preserve_failed_run_marker(
                started_at=started_at, stage=lambda: stage, run_id=run_id
            ):
                yield

    try:
        if args.sync:
            _validate_sync_paths(_sync_json_path(args.json), _sync_db_path(args.db))

        with tracked_ingest_lock():
            if args.all or args.harvest:
                stage = "harvest"
                set_run_stage(started_at=started_at, stage=stage, run_id=run_id)
                stage_started = time.monotonic()
                log.info(
                    "ingest start",
                    extra={"event": "ingest_started", "extra_data": {"stage": "harvest", "target": args.target, "endpoint": args.endpoint}},
                )
                before = _resume_snapshot()
                if before:
                    resume_from = before
                harvest_stats: dict[str, object] = {}
                counts["records"] = len(
                    harvest(
                        target=args.target,
                        endpoint=args.endpoint,
                        progress_interval_seconds=args.progress_interval_seconds,
                        fresh=args.fresh,
                        stats=harvest_stats,
                    )
                )
                counts["skipped"] = int(harvest_stats.get("skipped") or 0)
                counts["records_scanned"] = int(harvest_stats.get("scanned") or 0)
                counts["records_kept"] = int(harvest_stats.get("kept") or counts["records"] or 0)
                counts["records_dropped"] = dict(harvest_stats.get("dropped") or {})
                counts["dropped_total"] = int(
                    harvest_stats.get("dropped_total")
                    if harvest_stats.get("dropped_total") is not None
                    else sum(counts["records_dropped"].values())
                )
                duration = finish_stage("harvest")
                log.info(
                    "stage complete",
                    extra={"event": "stage_completed", "extra_data": {
                        "stage": "harvest",
                        "records": counts["records"],
                        "scanned": counts["records_scanned"],
                        "kept": counts["records_kept"],
                        "dropped": counts["records_dropped"],
                        "dropped_total": counts["dropped_total"],
                        "skipped": counts["skipped"],
                        "status": "ok",
                        "duration_s": duration,
                    }},
                )
            if args.all or args.normalize:
                # `--all` runs the whole pipeline; stage 2 precedes stage 3.
                stage = "normalize"
                set_run_stage(started_at=started_at, stage=stage, run_id=run_id)
                stage_started = time.monotonic()
                log.info(
                    "stage start",
                    extra={"event": "stage_started", "extra_data": {
                        "stage": "normalize", "limit": args.limit,
                    }},
                )
                paths = pipeline_paths()
                normalize_stats = normalize(
                    paths.harvested,
                    out_paths=paths,
                    limit=args.limit,
                )
                counts["normalized_records"] = int(normalize_stats["records"])
                counts["normalize_keyword_affected"] = int(
                    normalize_stats["keyword_affected"]
                )
                counts["normalize_placeholder_abstracts"] = int(
                    normalize_stats["placeholder_abstracts"]
                )
                counts["normalize_word_delta_total"] = int(
                    normalize_stats["word_delta_total"]
                )
                counts["filter_version"] = normalize_stats["filter_version"]
                counts["normalize_manifest_written"] = bool(
                    normalize_stats["manifest_written"]
                )
                duration = finish_stage("normalize")
                log.info(
                    "stage complete",
                    extra={"event": "stage_completed", "extra_data": {
                        "stage": "normalize",
                        "records": counts["normalized_records"],
                        "keyword_rule_enabled": normalize_stats["keyword_rule_enabled"],
                        "keyword_affected": counts["normalize_keyword_affected"],
                        "placeholder_abstracts": counts["normalize_placeholder_abstracts"],
                        "nonconvergent": normalize_stats["nonconvergent"],
                        "word_delta_total": counts["normalize_word_delta_total"],
                        "filter_version": counts["filter_version"],
                        "manifest_written": counts["normalize_manifest_written"],
                        "status": "ok",
                        "duration_s": duration,
                    }},
                )
            if args.all or args.filter:
                # Stage 3. `--all` runs it after normalize; it needs the manifest
                # stage 2 just wrote. A `--limit` run deletes that manifest, so
                # the filter stage finds none and refuses rather than trusting a
                # stale corpus count.
                stage = "filter"
                set_run_stage(started_at=started_at, stage=stage, run_id=run_id)
                stage_started = time.monotonic()
                log.info(
                    "stage start",
                    extra={"event": "stage_started", "extra_data": {
                        "stage": "filter",
                    }},
                )
                filter_stats = filter_records(
                    pipeline_paths().normalized, out_paths=pipeline_paths()
                )
                counts["filtered_scanned"] = int(filter_stats["scanned"])
                counts["filtered_kept"] = int(filter_stats["kept"])
                counts["filtered_dropped"] = filter_stats["dropped"]
                counts["filtered_dropped_total"] = int(filter_stats["dropped_total"])
                counts["filter_version"] = filter_stats["filter_version"]
                duration = finish_stage("filter")
                log.info(
                    "stage complete",
                    extra={"event": "stage_completed", "extra_data": {
                        "stage": "filter",
                        "scanned": counts["filtered_scanned"],
                        "kept": counts["filtered_kept"],
                        "dropped": counts["filtered_dropped"],
                        "dropped_total": counts["filtered_dropped_total"],
                        "filter_version": counts["filter_version"],
                        "status": "ok",
                        "duration_s": duration,
                    }},
                )
            if args.index or args.all:
                # Stage 4. `--all` reaches it after the filter wrote the
                # `refined.json` this stage reads.
                stage = "index"
                set_run_stage(started_at=started_at, stage=stage, run_id=run_id)
                stage_started = time.monotonic()
                log.info(
                    "stage start",
                    extra={"event": "stage_started", "extra_data": {"stage": "index", "source": args.json, "db": args.db}},
                )
                index_stats: dict[str, object] = {}
                counts["documents"] = build_index(
                    json_path=args.json,
                    db_path=args.db,
                    embed_chunk_size=args.embed_chunk_size,
                    fresh=args.fresh,
                    stats=index_stats,
                )
                if "device" in index_stats:
                    counts["device"] = index_stats["device"]
                counts["corpus_hash"] = index_stats.get("corpus_hash")
                counts["added"] = int(index_stats.get("added") or 0)
                duration = finish_stage("index")
                log.info(
                    "stage complete",
                    extra={"event": "stage_completed", "extra_data": {
                        "stage": "index",
                        "documents": counts["documents"],
                        "status": "ok",
                        "duration_s": duration,
                    }},
                )
            if args.upsert:
                stage = "upsert"
                set_run_stage(started_at=started_at, stage=stage, run_id=run_id)
                stage_started = time.monotonic()
                log.info(
                    "stage start",
                    extra={"event": "stage_started", "extra_data": {"stage": "upsert", "source": args.json, "db": args.db}},
                )
                upsert_stats: dict[str, object] = {}
                counts["documents_updated"] = upsert_index(
                    json_path=args.json,
                    db_path=args.db,
                    embed_chunk_size=args.embed_chunk_size,
                    stats=upsert_stats,
                    allow_mass_delete=args.allow_mass_delete,
                )
                counts["documents"] = int(upsert_stats.get("documents") or 0)
                counts["documents_unchanged"] = int(upsert_stats.get("unchanged") or 0)
                counts["documents_reembedded"] = int(upsert_stats.get("reembedded") or 0)
                counts["documents_metadata_updated"] = int(
                    upsert_stats.get("metadata_updated") or 0
                )
                counts["added"] = int(upsert_stats.get("added") or 0)
                if "device" in upsert_stats:
                    counts["device"] = upsert_stats["device"]
                counts["corpus_hash"] = upsert_stats.get("corpus_hash")
                log.info(
                    "stage complete",
                    extra={"event": "stage_completed", "extra_data": {
                        "stage": "upsert",
                        "updated": counts["documents_updated"],
                        "reembedded": counts["documents_reembedded"],
                        "metadata_updated": counts["documents_metadata_updated"],
                        "unchanged": counts["documents_unchanged"],
                        "documents": counts["documents"],
                        "status": "ok",
                        "duration_s": finish_stage("upsert"),
                    }},
                )
            if args.sync:
                stage = "sync"
                set_run_stage(started_at=started_at, stage=stage, run_id=run_id)
                stage_started = time.monotonic()
                log.info(
                    "stage start",
                    extra={"event": "stage_started", "extra_data": {"stage": "sync", "source": args.json, "db": args.db}},
                )
                harvest_stats: dict[str, object] = {}
                sync_result = incremental_harvest(
                    endpoint=args.endpoint,
                    stats=harvest_stats,
                    full=args.full,
                )

                upsert_stats: dict[str, object] = {}
                upsert_index(
                    json_path=args.json,
                    db_path=args.db,
                    embed_chunk_size=args.embed_chunk_size,
                    stats=upsert_stats,
                )
                deleted_from_index = delete_index_records(
                    sync_result["deleted_identifiers"],
                    db_path=args.db,
                )

                # The harvest watermark is already advanced inside
                # `incremental_harvest`; this point is post-upsert/post-delete
                # only, so a failure there leaves the harvest state in place.
                _clear_sync_failure()

                counts["records_seen"] = int(sync_result["records_seen"])
                counts["records_scanned"] = int(sync_result.get("scanned") or counts["records_seen"])
                counts["tombstones"] = int(sync_result.get("tombstones") or 0)
                counts["invalid"] = int(sync_result.get("invalid") or 0)
                dropped_by_reason = sync_result.get("dropped")
                if dropped_by_reason is None:
                    dropped_by_reason = {
                        reason: count
                        for reason, count in (
                            ("deleted", counts["tombstones"]),
                            ("unsuitable", counts["invalid"]),
                        )
                        if count
                    }
                counts["records_dropped"] = dict(dropped_by_reason)
                counts["dropped_total"] = int(
                    sync_result.get("dropped_total")
                    if sync_result.get("dropped_total") is not None
                    else sum(counts["records_dropped"].values())
                )
                counts["records_kept"] = int(
                    sync_result.get("records_kept")
                    if sync_result.get("records_kept") is not None
                    else max(0, counts["records_scanned"] - counts["dropped_total"])
                )
                counts["records_added"] = int(sync_result["records_added"])
                # The rows the accompanying upsert actually inserted, which is
                # the same definition as every other stage's `added`: a record
                # already in the collection was updated, not added.
                counts["added"] = int(upsert_stats.get("added") or 0)
                counts["records_removed"] = int(sync_result["records_removed"])
                counts["tombstones"] = int(sync_result["tombstones"])
                counts["invalid"] = int(sync_result["invalid"])
                counts["skipped"] = int(sync_result.get("skipped") or 0)
                counts["documents_updated"] = int(upsert_stats.get("updated") or 0)
                counts["documents_reembedded"] = int(upsert_stats.get("reembedded") or 0)
                counts["documents_metadata_updated"] = int(
                    upsert_stats.get("metadata_updated") or 0
                )
                counts["documents_unchanged"] = int(upsert_stats.get("unchanged") or 0)
                counts["documents_deleted_from_index"] = deleted_from_index
                counts["documents"] = max(
                    0,
                    int(upsert_stats.get("documents") or 0) - deleted_from_index,
                )
                if "device" in upsert_stats:
                    counts["device"] = upsert_stats["device"]
                counts["corpus_hash"] = upsert_stats.get("corpus_hash")
                log.info(
                    "stage complete",
                    extra={"event": "stage_completed", "extra_data": {
                        "stage": "sync",
                        "from": sync_result["from"],
                        "until": sync_result["until"],
                        "records_seen": counts["records_seen"],
                        "scanned": counts["records_scanned"],
                        "kept": counts["records_kept"],
                        "dropped": counts["records_dropped"],
                        "dropped_total": counts["dropped_total"],
                        "skipped": counts["skipped"],
                        "added": counts["records_added"],
                        "removed": counts["records_removed"],
                        "updated": counts["documents_updated"],
                        "unchanged": counts["documents_unchanged"],
                        "documents": counts["documents"],
                        "status": "ok",
                        "duration_s": finish_stage("sync"),
                    }},
                )
            if args.all:
                # A fresh pipeline run supersedes any interrupted incremental
                # change set. The next --sync starts a fresh, safe overlap scan.
                reset_incremental_sync_state()

            if args.query:
                stage = "query"
                set_run_stage(started_at=started_at, stage=stage, run_id=run_id)
                stage_started = time.monotonic()
                results = query_demo(
                    args.query, db_path=args.db, min_similarity=args.min_similarity
                )
                for item in results:
                    print(f"[{item['rank']}] {item['score']:.4f}  {item['title']}")
                if not results:
                    print(
                        f"No document reached similarity >= {args.min_similarity:.2f}.",
                        file=sys.stderr,
                    )
                log.info("stage complete", extra={"event": "stage_completed", "extra_data": {
                    "stage": "query",
                    "status": "ok",
                    "duration_s": finish_stage("query"),
                }})

            # Persist the successful run and clear its marker before releasing
            # the ingestion lock, so another process cannot mistake this run
            # for an interrupted one or overwrite its marker.
            run_duration = elapsed()
            counts["stage_durations_s"] = stage_durations
            try:
                _write_run_summary(
                    status="ok",
                    stage=stage,
                    started_at=started_at,
                    duration_s=run_duration,
                    counts=counts,
                    resume_from=resume_from,
                    run_id=run_id,
                )
            except OSError as error:
                log.error(
                    "ingest history write failed",
                    extra={"extra_data": {"error": "{}: {}".format(type(error).__name__, error)}},
                )
            finish_run()
    except IngestLocked as error:
        log.error("INGEST REFUSED", extra={"event": "ingest_refused", "extra_data": {"reason": str(error)}})
        return 2
    except Exception as error:  # noqa: BLE001 - the last line must state the cause
        blocked_counts: dict[str, object] = {}
        if isinstance(error, OAIRecordError):
            blocked_counts = {
                "scanned": error.records_seen,
                "kept": error.records_kept,
                "dropped": error.dropped,
                "dropped_total": sum(error.dropped.values()),
                "blocked_identifier": error.identifier or "-",
                "blocked_reason": error.reason,
            }
            log.error(
                "OAI SYNC BLOCKED",
                extra={"event": "oai_sync_blocked", "extra_data": {
                    "code": "OAI_RECORD_BLOCKED",
                    "error": str(error),
                    **blocked_counts,
                }},
            )
            try:
                _write_sync_failure(error)
            except OSError as marker_error:
                log.error(
                    "OAI SYNC FAILURE MARKER WRITE FAILED",
                    extra={"event": "ingest_failure_marker_write_failed", "extra_data": {"error": str(marker_error)}},
                )
        log.error(
            "INGEST FAILED",
            extra={"event": "ingest_failed", "extra_data": {
                "stage": stage,
                "duration_s": time.monotonic() - stage_started,
                "run_duration_s": elapsed(),
                **blocked_counts,
                "error": "{}: {}".format(type(error).__name__, error),
            }},
            exc_info=True,
        )
        # Deliberately no history entry: `data/history.json` records runs that
        # moved the corpus forward. A failure produced nothing to point at, and
        # an entry claiming one would let `/ready` report stale success or a
        # half-finished run as if it were data.
        return 1

    log.info(
        "ingest complete",
        extra={"event": "ingest_completed", "extra_data": {
            "run_duration_s": run_duration,
            "stage_durations_s": stage_durations,
            **{name: value for name, value in counts.items() if name != "stage_durations_s"},
        }},
    )
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
