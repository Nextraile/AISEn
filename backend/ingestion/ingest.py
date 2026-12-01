"""Single ingestion path for the Undip semantic search index.

Harvests OAI-PMH records from the Undip eprints repository, writes a clean
JSON file, and builds the Chroma collection the API serves.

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
import logging
import sys
import time
from typing import Sequence

# `chromadb` and `resolve_device` are re-exported for the tests, which patch
# `ingest.chromadb.PersistentClient` and `ingest.resolve_device`; the moved index
# code resolves both through this module. Do not remove them as unused.
import chromadb
from common.log import configure_logging
from common.device import resolve_device
from . import settings
from .settings import SETTINGS

log = logging.getLogger("aisen.ingest")

# Stored in document metadata when the repository has no date. It is data, not
# a message, and it is displayed to users, so it stays Indonesian.
UNKNOWN_DATE = "Tanggal tidak diketahui"


# ---- compatibility re-exports ----------------------------------------------
# Temporary. tests/test_ingest.py reaches these through `ingestion.ingest`.
# Removal condition: when the suite imports from the new modules directly, or
# at the end of the refactor series, whichever comes first.
from .locking import IngestLocked, ingest_lock
from .reporting import _utc_now, _format_duration, _write_run_summary
from .paths import (
    harvest_paths, sync_state_path, sync_pending_path,
    sync_failure_path, index_state_path,
)
from .journal import (
    _atomic_write, _load_harvest_state, _read_journal,
    _write_harvest_journal_snapshot,
)
from .harvest import (
    OAIRecordError, _as_list, _default_records, _first, _record_url,
    _resume_snapshot, _OAI_NS, _page_cursor, _page_record_count, harvest,
    is_valid_record, record_to_item,
)
from .sync_state import (
    _validate_sync_paths, _write_sync_failure, _clear_sync_failure,
    save_incremental_sync_state, reset_incremental_sync_state,
)
from .sync import (
    incremental_harvest, _merge_oai_changes, _parse_oai_datestamp,
    _format_oai_datestamp, OAI_SYNC_OVERLAP, OAI_DAY_GRANULARITY,
    OAI_SECOND_GRANULARITY,
)
from .index import (
    INDEX_ID_SCHEME, delete_index_records, _record_id, _index_payload,
    _corpus_fingerprint, _load_index_state, _write_index_state,
    _resumable_stored_ids, _existing_collection, _encode_in_chunks,
    _append_vectors, _cached_vectors, _clear_vectors, build_index,
    upsert_index, query_demo,
)



# ---- CLI -------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    s = settings.get()
    parser = argparse.ArgumentParser(
        description=(
            "Harvest eprints, build or incrementally update the Chroma index, "
            "or run a sample query. Run from backend/."
        )
    )
    parser.add_argument("--harvest", action="store_true", help="harvest OAI-PMH into JSON")
    parser.add_argument("--index", action="store_true", help="build or resume the Chroma index")
    parser.add_argument(
        "--upsert",
        action="store_true",
        help="update only changed records in an existing stable-ID Chroma index",
    )
    parser.add_argument(
        "--sync",
        action="store_true",
        help="harvest OAI changes, update Chroma, then advance the sync checkpoint",
    )
    parser.add_argument("--all", action="store_true", help="harvest, then index")
    parser.add_argument("--query", metavar="TEXT", help="run a query against the index")
    parser.add_argument(
        "--target",
        type=int,
        default=s.ingest_target,
        help="number of valid records to collect",
    )
    parser.add_argument(
        "--progress-every",
        type=int,
        default=s.progress_every,
        help="log a harvest progress line every N valid records",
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
        default=s.ingest_json_path,
        help="path of the harvested JSON file",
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
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    configure_logging("aisen.ingest")
    parser = build_parser()
    args = parser.parse_args(argv)

    if not (args.harvest or args.index or args.upsert or args.sync or args.all or args.query):
        parser.error("choose one of --harvest, --index, --upsert, --sync, --all, --query")

    if args.sync and (args.harvest or args.index or args.upsert or args.all or args.query):
        parser.error("--sync cannot be combined with other operation flags")

    started_at = _utc_now()
    started = time.monotonic()
    counts: dict[str, object] = {}
    stage = (
        "harvest"
        if (args.all or args.harvest)
        else (
            "index"
            if args.index
            else ("upsert" if args.upsert else ("sync" if args.sync else "query"))
        )
    )
    # What this run inherited, so a history entry for a 500-record run that
    # started at 200 is explainable instead of looking like a shrunk corpus.
    resume_from: dict | None = None

    def elapsed() -> float:
        return time.monotonic() - started

    try:
        if args.sync:
            _validate_sync_paths(args.json, args.db)

        with ingest_lock():
            if args.all or args.harvest:
                stage = "harvest"
                log.info(
                    "ingest start",
                    extra={"extra_data": {"stage": "harvest", "target": args.target, "endpoint": args.endpoint}},
                )
                before = _resume_snapshot()
                if before:
                    resume_from = before
                harvest_stats: dict[str, int] = {}
                counts["records"] = len(
                    harvest(
                        target=args.target,
                        endpoint=args.endpoint,
                        output=args.json,
                        progress_every=args.progress_every,
                        fresh=args.fresh,
                        stats=harvest_stats,
                    )
                )
                counts["skipped"] = int(harvest_stats.get("skipped") or 0)
                log.info(
                    "stage complete",
                    extra={"extra_data": {
                        "stage": "harvest",
                        "records": counts["records"],
                        "skipped": counts["skipped"],
                        "took": _format_duration(elapsed()),
                    }},
                )
            if args.all or args.index:
                stage = "index"
                log.info(
                    "stage start",
                    extra={"extra_data": {"stage": "index", "source": args.json, "db": args.db}},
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
                counts["added"] = int(index_stats.get("added") or 0)
                log.info(
                    "stage complete",
                    extra={"extra_data": {
                        "stage": "index",
                        "documents": counts["documents"],
                        "took": _format_duration(elapsed()),
                    }},
                )
            if args.upsert:
                stage = "upsert"
                log.info(
                    "stage start",
                    extra={"extra_data": {"stage": "upsert", "source": args.json, "db": args.db}},
                )
                upsert_stats: dict[str, object] = {}
                counts["documents_updated"] = upsert_index(
                    json_path=args.json,
                    db_path=args.db,
                    embed_chunk_size=args.embed_chunk_size,
                    stats=upsert_stats,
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
                log.info(
                    "stage complete",
                    extra={"extra_data": {
                        "stage": "upsert",
                        "updated": counts["documents_updated"],
                        "reembedded": counts["documents_reembedded"],
                        "metadata_updated": counts["documents_metadata_updated"],
                        "unchanged": counts["documents_unchanged"],
                        "documents": counts["documents"],
                        "took": _format_duration(elapsed()),
                    }},
                )
            if args.sync:
                stage = "sync"
                log.info(
                    "stage start",
                    extra={"extra_data": {"stage": "sync", "source": args.json, "db": args.db}},
                )
                harvest_stats: dict[str, object] = {}
                sync_result = incremental_harvest(
                    endpoint=args.endpoint,
                    output=args.json,
                    stats=harvest_stats,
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

                # Advance the cursor last: a failure in harvest, upsert, or
                # deletion leaves the old window in place for a safe retry.
                save_incremental_sync_state(sync_result["state"])
                _clear_sync_failure()

                counts["records_seen"] = int(sync_result["records_seen"])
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
                log.info(
                    "stage complete",
                    extra={"extra_data": {
                        "stage": "sync",
                        "from": sync_result["from"],
                        "until": sync_result["until"],
                        "records_seen": counts["records_seen"],
                        "skipped": counts["skipped"],
                        "added": counts["records_added"],
                        "removed": counts["records_removed"],
                        "updated": counts["documents_updated"],
                        "unchanged": counts["documents_unchanged"],
                        "documents": counts["documents"],
                        "took": _format_duration(elapsed()),
                    }},
                )
            if args.all:
                # A full harvest and index supersede any interrupted incremental
                # change set. The next --sync starts a fresh, safe overlap scan.
                reset_incremental_sync_state()

            if args.query:
                stage = "query"
                results = query_demo(
                    args.query, db_path=args.db, min_similarity=args.min_similarity
                )
                for item in results:
                    print(f"[{item['peringkat']}] {item['skor']:.4f}  {item['judul']}")
                if not results:
                    print(
                        f"No document reached similarity >= {args.min_similarity:.2f}.",
                        file=sys.stderr,
                    )
    except IngestLocked as error:
        log.error("INGEST REFUSED", extra={"extra_data": {"reason": error}})
        return 2
    except Exception as error:  # noqa: BLE001 - the last line must state the cause
        if isinstance(error, OAIRecordError):
            log.error(
                "OAI SYNC BLOCKED",
                extra={"extra_data": {
                    "code": "OAI_RECORD_BLOCKED",
                    "error": str(error),
                }},
            )
            try:
                _write_sync_failure(error)
            except OSError as marker_error:
                log.error(
                    "OAI SYNC FAILURE MARKER WRITE FAILED",
                    extra={"extra_data": {"error": marker_error}},
                )
        log.error(
            "INGEST FAILED",
            extra={"extra_data": {
                "stage": stage,
                "after": _format_duration(elapsed()),
                "error": "{}: {}".format(type(error).__name__, error),
            }},
            exc_info=True,
        )
        # Deliberately no history entry: `data/history.json` records runs that
        # moved the corpus forward. A failure produced nothing to point at, and
        # an entry claiming one would let `/ready` report stale success or a
        # half-finished run as if it were data.
        return 1

    _write_run_summary(
        status="ok",
        stage=stage,
        started_at=started_at,
        duration_s=elapsed(),
        counts=counts,
        resume_from=resume_from,
    )
    log.info(
        "ingest complete",
        extra={"extra_data": {
            "took": _format_duration(elapsed()),
            **{name: value for name, value in counts.items()},
        }},
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
