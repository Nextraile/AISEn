"""Seed `harvested.jsonl` from the saved raw records dump (plan §7).

A one-off migration, not a pipeline stage: it converts
`.opencode/raw/records.jsonl` into the stage-1 artifact so stages 2-4 can run on
the real corpus without the network. It is not wired into `--all`; run it as
`python -m ingestion.seed_from_export` from `backend/`.

The record shape is not reimplemented here. `_harvested_record` and `_dublin_core`
decide every field, so the seeded file is what stage 1 would write for the same
input. The one field the seed cannot reproduce is the page identity: the dump
keeps no page boundary, so `page_sha256` is empty (plan §3, §7).

It converts already-parsed JSON, so it exercises none of stage 1's `U+FFFE`
repair, none of `sickle` and none of `_page_cursor`. A seeded run proves stages
2-4 and nothing about stage 1.

Run under `-m`, this file *is* `__main__`, while `journal._write` looks for the
`ingest` module to reach `_atomic_write` -- a name the real entry point exports
and this one used to lack, so every run of the documented command raised
`AttributeError` (the suite passed only because it imported `ingestion.ingest`
for that side effect). This module writes its own two files, so it calls
`journal._atomic_write` directly and does not depend on that lookup; the
artifact is streamed, not handed to it. Do not reintroduce `_write` here, and do
not "fix" it by importing `ingestion.ingest`, which would load Chroma and torch
for a migration.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from .harvest import (
    DC_FIELDS, STATE_SCHEMA, _dublin_core, _harvested_record,
)
from .journal import _atomic_write, _fsync_directory

# Not `journal._write`: that indirection exists so the suite can substitute
# `ingest._atomic_write`, and it resolves the `ingest` module at call time. Under
# `python -m ingestion.seed_from_export` no `ingest` module is loaded and
# `__main__` is this file, so the lookup found no `_atomic_write` and every run
# of the documented command raised `AttributeError` (the suite only passed
# because it imported `ingestion.ingest` for the side effect). A migration
# writes its own two files, so it names the helper directly; the artifact is
# streamed below rather than passed to `_atomic_write` at all.
from .paths import harvest_paths, pipeline_paths
from .reporting import _utc_now
from .sync import (
    OAI_SECOND_GRANULARITY, _format_oai_datestamp, _granularity_unit,
    _parse_oai_datestamp,
)

log = logging.getLogger("aisen.ingest")

# The dump as the raw harvester left it. Resolved from this file, not from the
# CWD: `python -m ingestion.seed_from_export` runs from `backend/`, and the dump
# lives at the repository root's `.opencode/raw/`.
_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DUMP = _REPO_ROOT / ".opencode" / "raw" / "records.jsonl"

# The dump's datestamps carry seconds (`2020-01-07T01:33:19Z`), so a day-unit
# window would be coarse if the endpoint advertises seconds. Identify is not
# reachable during a migration, so the choice is an explicit assumption: second
# granularity, which is what the dump shape shows. A day-granularity endpoint
# accepts a second-granularity `from`, so the mistake is a narrower window, not
# a rejected one.
_DUMP_GRANULARITY = OAI_SECOND_GRANULARITY

def _harvested_lines(records):
    """Serialize records as JSONL, one object per line (stage 1's format)."""
    return "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)


def _dump_record(line_no: int, entry: dict, receipt_index: int) -> tuple[dict, list[str]]:
    """One dump line as a `harvested.jsonl` record, plus the extras dropped.

    `receipt_index` is assigned by the caller: it is the 0-based record ordinal
    in dump order, the start of the global counter (plan §3, §7).
    """
    metadata = entry.get("metadata")
    if not isinstance(metadata, dict):
        raise ValueError(
            f"line {line_no}: metadata is "
            f"{type(metadata).__name__}, not a mapping"
        )
    deleted = bool(entry.get("deleted"))
    # The dump can carry elements `oai_dc` does not define (`doi` on 12 records).
    # `_dublin_core` keeps only the fifteen `DC_FIELDS`, which is what stage 1
    # writes, but the seed reports what it dropped rather than doing it silently.
    extras = [key for key in metadata if key not in DC_FIELDS]
    dc = {} if deleted else _dublin_core(metadata)
    record = _harvested_record(
        oai_identifier=str(entry.get("identifier") or "").strip(),
        oai_datestamp=str(entry.get("datestamp") or ""),
        deleted=deleted,
        sets=[str(value) for value in (entry.get("set_spec") or [])],
        receipt_index=receipt_index,
        # No page survived the dump, so there is no page identity (plan §7).
        page_sha256="",
        dc=dc,
    )
    return record, extras

def _seed(
    dump_path: Path, handle, stage: dict,
) -> tuple[int, datetime | None]:
    """Stream the dump into `handle`, returning the newest datestamp.

    The dump is 156 MB, so it is read one line at a time, converted, and written
    as it is read rather than parsed as one document. Nothing is buffered: the
    artifact is several times the dump's size, and holding it would make the peak
    memory a multiple of the output rather than of one record.

    `stage` receives the accounting the caller logs; the records themselves are
    written, not collected.
    """
    latest: datetime | None = None
    dropped: dict[str, int] = {}
    extras_counter: dict[str, int] = {}
    kept = 0
    scanned = 0
    # `receipt_index` counts records, not physical lines: a blank line takes no
    # ordinal, so the numbering still matches the order stage 2 reads.
    receipt_index = 0

    with dump_path.open("r", encoding="utf-8") as dump:
        for physical_line, line in enumerate(dump, start=1):
            if not line.strip():
                continue
            scanned += 1
            try:
                entry = json.loads(line)
            except ValueError as error:
                raise ValueError(
                    f"{dump_path}: line {physical_line} is not valid JSON: {error}"
                ) from error
            if not isinstance(entry, dict):
                dropped["invalid_entry"] = dropped.get("invalid_entry", 0) + 1
                continue

            record, extras = _dump_record(physical_line, entry, receipt_index)
            for key in extras:
                extras_counter[key] = extras_counter.get(key, 0) + 1
            handle.write(_harvested_lines([record]))
            kept += 1
            receipt_index += 1

            value = str(entry.get("datestamp") or "").strip()
            if value:
                try:
                    parsed = _parse_oai_datestamp(value, _DUMP_GRANULARITY)
                except ValueError:
                    dropped["unparsable_datestamp"] = (
                        dropped.get("unparsable_datestamp", 0) + 1
                    )
                else:
                    if latest is None or parsed > latest:
                        latest = parsed

    stage.update({
        "scanned": scanned,
        "kept": kept,
        "dropped": dropped,
        "dropped_total": sum(dropped.values()),
        "extras": extras_counter,
    })
    return kept, latest

def seed(
    dump_path: str | Path | None = None,
    *,
    fresh: bool = False,
    temp_dir: str | Path | None = None,
) -> dict:
    """Convert the raw dump into `harvested.jsonl` and write the sync watermark.

    Refuses to overwrite an existing artifact unless `fresh` is set, because the
    artifact is the corpus every later stage reads and a silent replacement
    would renumber the global `receipt_index` under a running sync.
    """
    source = Path(dump_path) if dump_path is not None else DEFAULT_DUMP
    if not source.is_file():
        raise FileNotFoundError(f"raw records dump not found: {source}")

    paths = harvest_paths(temp_dir)
    harvested_path = pipeline_paths(temp_dir).harvested
    state_path = paths["state"]

    if not fresh and harvested_path.exists():
        raise FileExistsError(
            f"{harvested_path} already exists. The seed renumbers the global "
            "receipt_index from 0 in dump order, so overwriting it discards "
            "every version recorded by a later --sync. Re-run with --fresh to "
            "discard the artifact and the watermark first."
        )

    if fresh:
        # Both go before anything is read, so a refused or failing seed leaves
        # neither an artifact nor a watermark behind to disagree with.
        for path in {harvested_path, state_path}:
            path.unlink(missing_ok=True)

    started = time.monotonic()
    # Streamed into a sibling temp file and renamed, so the peak memory is one
    # record and a crash leaves the artifact absent rather than partial. Unlike
    # the harvest, there is no page cursor to commit, so a partial artifact
    # would be a partial corpus with no resume point -- hence the rename.
    harvested_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = harvested_path.with_name(harvested_path.name + ".tmp")
    stage: dict = {}
    try:
        with tmp_path.open("w", encoding="utf-8") as handle:
            kept, latest = _seed(source, handle, stage)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, harvested_path)
        _fsync_directory(harvested_path.parent)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    duration = round(time.monotonic() - started, 1)

    extras = stage.pop("extras")
    dropped = stage["dropped"]
    if extras:
        log.warning(
            "seed dropped metadata elements oai_dc does not define",
            extra={"event": "seed_extras_dropped", "extra_data": {
                "elements": extras,
                "records": sum(extras.values()),
            }},
        )

    from_at: str = ""
    if latest is not None:
        window_start = latest - _granularity_unit(_DUMP_GRANULARITY)
        from_at = _format_oai_datestamp(window_start, _DUMP_GRANULARITY)
    else:
        log.warning(
            "seed found no usable datestamp; the watermark has no window",
            extra={"event": "seed_watermark_unavailable"},
        )

    _atomic_write(state_path, json.dumps({
        "schema": STATE_SCHEMA,
        "from": from_at,
        "from_granularity": _DUMP_GRANULARITY,
        # Recorded so a later sync can tell where the watermark came from: this
        # was never a live Identify response.
        "granularity_assumed": True,
        "source": str(source),
        "updated_at": _utc_now(),
    }, indent=2) + "\n")

    line = {
        "stage": "seed",
        "scanned": stage["scanned"],
        "kept": stage["kept"],
        "dropped": dropped,
        "dropped_total": stage["dropped_total"],
        "status": "ok",
        "duration_s": duration,
        "from": from_at,
        "from_granularity": _DUMP_GRANULARITY,
    }
    log.info("stage complete", extra={"event": "stage_completed", "extra_data": line})
    return {"records": kept, **line}

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m ingestion.seed_from_export",
        description=(
            "Convert the saved raw OAI records dump into harvested.jsonl and "
            "write the sync watermark. Not a pipeline stage."
        ),
    )
    parser.add_argument(
        "dump", nargs="?", default=None,
        help=f"raw records dump (default: {DEFAULT_DUMP})",
    )
    parser.add_argument(
        "--fresh", action="store_true",
        help="discard an existing harvested.jsonl and harvest_state.json first",
    )
    parser.add_argument(
        "--temp-dir", default=None,
        help="where harvested.jsonl and its watermark go (default: TEMP_DIR)",
    )
    return parser

def main(argv: list[str] | None = None) -> int:
    from common.log import configure_logging

    args = build_parser().parse_args(argv)
    configure_logging("aisen.ingest")
    seed(args.dump, fresh=args.fresh, temp_dir=args.temp_dir)
    return 0

if __name__ == "__main__":
    sys.exit(main())
