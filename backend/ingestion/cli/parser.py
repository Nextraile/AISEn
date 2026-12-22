"""Argument parser and path helpers for the ingestion CLI."""

from __future__ import annotations

import argparse
from pathlib import Path

from ingestion.support import settings


def _sync_json_path(json_path: str | None) -> Path:
    """The corpus `--sync` will read: its `--json`, or the configured corpus."""
    return Path(json_path) if json_path is not None else Path(settings.get().ingest_json_path)


def _sync_db_path(db_path: str | None) -> Path:
    return Path(db_path) if db_path is not None else Path(settings.get().db_path)


def build_parser() -> argparse.ArgumentParser:
    s = settings.get()
    parser = argparse.ArgumentParser(
        description=(
            "Harvest eprints2, build or incrementally update the Chroma index, "
            "or run a sample query. Run from backend/."
        )
    )
    parser.add_argument("--harvest", action="store_true", help="harvest OAI-PMH 2.0 into TEMP_DIR/harvested.jsonl")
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
        "--endpoint", default=s.oai_endpoint, help="OAI-PMH 2.0 endpoint URL"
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
