"""The stage-3 filter loop: version resolution, the ladder, and both outputs."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path

from ..harvest.records import UNKNOWN_DATE, _as_list, _first
from ..normalize.rules import NORMALIZATION_VERSION
from ..reporting import ProgressReporter
from ..support import durable
from ..support.paths import pipeline_paths
from .ladder import (
    _filter_reason,
    _receipt_index,
    _version_key,
)
from .verify import (
    _count_json_array,
    _count_jsonl_lines,
    _read_normalize_manifest,
    verify_outputs,
)
from .version import filter_version

log = logging.getLogger("aisen.ingest")


def _iter_records(path: Path):
    """Yield each parsed record in file order; a blank line is skipped."""
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if stripped:
                yield json.loads(stripped)


def _refined_element(record: dict, version: str) -> dict:
    """The `refined.json` element for a kept record.

    The seven `_index_payload` metadata keys, kept as the record already holds
    them (`title`/`description` original, `date` falling back to `UNKNOWN_DATE`
    when absent), plus the converged copies and the source metadata stage 4
    records. `creators` is normalized to the list `_index_payload` joins.
    """
    element = {
        "title": record["title"],
        "creators": _as_list(record.get("creators")),
        "url": record.get("url", ""),
        "description": record["description"],
        "date": _first(record.get("date"), UNKNOWN_DATE),
        "oai_identifier": str(record.get("oai_identifier") or ""),
        "oai_datestamp": str(record.get("oai_datestamp") or ""),
        "title_normalized": record.get("title_normalized", record["title"]),
        "description_normalized": record.get(
            "description_normalized", record["description"]
        ),
        "abstract_word_count": int(record.get("abstract_word_count") or 0),
        "dc_type": _as_list(record.get("dc_type")),
        "dc_subject": _as_list(record.get("dc_subject")),
        "dc_language": _as_list(record.get("dc_language")),
        "dc_publisher": _as_list(record.get("dc_publisher")),
        "sets": _as_list(record.get("sets")),
        "filter_version": version,
        "normalization_version": record.get(
            "normalization_version", NORMALIZATION_VERSION
        ),
        "receipt_index": int(record.get("receipt_index") or 0),
    }
    return element


def filter_records(
    source_path: str | Path,
    *,
    out_paths=None,
    temp_dir: str | Path | None = None,
) -> dict:
    """Run stage 3: resolve versions, apply the ladder, write both outputs.

    Two passes over `normalized.jsonl`, the corpus never held in memory. Pass 0
    builds `latest {key: max(receipt_index)}` over every line, tombstones
    included. The write pass re-derives the same map and decides each record,
    appending a verdict line to `filtered.jsonl.tmp` and, when kept, a streamed
    element to `refined.json.tmp` in the same iteration. Both are fsynced, then
    `refined.json` is renamed first and `filtered.jsonl` second: a crash between
    the renames leaves a valid `refined.json`, and the stale `filtered.jsonl` is
    harmless because the rerun repairs both.

    Refuses -- rather than guesses -- when the normalize manifest is missing,
    when its `input_sha256` no longer matches `harvested.jsonl` on disk, when
    its `filter_version` differs from this code's, when its `record_count`
    disagrees with the lines `normalized.jsonl` actually holds, or when
    `filtered.jsonl` and `refined.json` disagree on line count, input hash or
    `filter_version`.
    """
    source_path = Path(source_path)
    out_paths = out_paths or pipeline_paths(temp_dir)
    version = filter_version()

    manifest = _read_normalize_manifest(out_paths.normalize_manifest)
    if manifest.get("filter_version") != version:
        raise ValueError(
            f"{out_paths.normalize_manifest} was written by filter_version "
            f"{manifest.get('filter_version')!r}, this code is {version!r}: "
            "re-run --normalize"
        )
    try:
        harvested_sha256 = hashlib.sha256(
            out_paths.harvested.read_bytes()
        ).hexdigest()
    except FileNotFoundError:
        raise ValueError(
            f"{out_paths.harvested} is missing: the normalize manifest refers to "
            "a harvest that is no longer on disk; re-run --harvest and --normalize"
        ) from None
    if manifest.get("input_sha256") != harvested_sha256:
        raise ValueError(
            f"{out_paths.normalize_manifest} records input_sha256 "
            f"{manifest.get('input_sha256')!r} but {out_paths.harvested} is "
            f"{harvested_sha256!r}: the harvest changed after normalize; "
            "re-run --normalize"
        )

    try:
        source_path.open("r", encoding="utf-8").close()
    except FileNotFoundError:
        raise ValueError(
            f"{source_path} is missing: run --normalize first"
        ) from None

    # The manifest promises a corpus size; check the file stage 3 is about to
    # read actually holds it. `record_count` is what stage 2 wrote, so a file
    # truncated after that (or a `--limit` run that left a stale manifest) is
    # refused here instead of being filtered into a smaller collection.
    promised = manifest.get("record_count")
    if promised is not None:
        on_disk = _count_jsonl_lines(source_path)
        if on_disk != int(promised):
            raise ValueError(
                f"{out_paths.normalize_manifest} records record_count "
                f"{promised!r} but {source_path} holds {on_disk} records: the "
                "corpus is truncated; re-run --normalize without --limit, or "
                "--fresh if the harvest changed"
            )

    # ---- Pass 0: version resolution over every line -------------------------
    latest: dict[str, int] = {}
    owner: dict[str, int] = {}
    scanned = 0
    for record in _iter_records(source_path):
        scanned += 1
        key = _version_key(record)
        if key is None:
            continue
        receipt_index = _receipt_index(record)
        if receipt_index > latest.get(key, -1):
            latest[key] = receipt_index
            owner[key] = scanned
        elif receipt_index == latest[key]:
            # A tie leaves two lines with the same stable id; `index.py` would
            # refuse the duplicate later and blame stage 1 for a stage-2 defect.
            raise ValueError(
                f"{source_path} lines {owner[key]} and {scanned} share "
                f"identifier {key!r} and receipt_index {receipt_index}: "
                "receipt_index must be unique per identifier"
            )

    # ---- write pass: decide and write both artifacts in one iteration -------
    out_paths.filtered.parent.mkdir(parents=True, exist_ok=True)
    filtered_tmp = out_paths.filtered.with_name(out_paths.filtered.name + ".tmp")
    refined_tmp = out_paths.refined.with_name(out_paths.refined.name + ".tmp")

    kept = 0
    dropped: dict[str, int] = {}
    progress = ProgressReporter(
        "filter", total=scanned, message="filter progress"
    )

    def filter_snapshot() -> tuple[int, dict[str, object]]:
        return kept + sum(dropped.values()), {
            "kept": kept,
            "dropped": dropped.copy(),
            "dropped_total": sum(dropped.values()),
        }

    with filtered_tmp.open("w", encoding="utf-8") as verdicts, refined_tmp.open(
        "w", encoding="utf-8"
    ) as refined:
        refined.write("[")
        done = 0
        for record in progress.iterate(_iter_records(source_path), filter_snapshot):
            done += 1
            reason = _filter_reason(record, latest)
            verdict = {
                "oai_identifier": str(record.get("oai_identifier") or ""),
                "receipt_index": int(record.get("receipt_index") or 0),
                "verdict": "rejected" if reason else "kept",
                "reason": reason,
                "filter_version": version,
            }
            verdicts.write(
                json.dumps(verdict, ensure_ascii=False, sort_keys=True) + "\n"
            )
            if reason is None:
                if kept:
                    refined.write(",")
                refined.write(
                    json.dumps(
                        _refined_element(record, version),
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                )
                kept += 1
            else:
                dropped[reason] = dropped.get(reason, 0) + 1
            progress.report(
                done,
                extra={
                    "kept": kept,
                    "dropped": dropped.copy(),
                    "dropped_total": sum(dropped.values()),
                },
            )
        refined.write("]")
        verdicts.flush()
        os.fsync(verdicts.fileno())
        refined.flush()
        os.fsync(refined.fileno())

    # Reconciliation before the renames: a short or long file never lands.
    dropped_total = sum(dropped.values())
    if done != scanned:
        raise RuntimeError(
            f"filter reconciliation failed for {source_path}: "
            f"{scanned} lines scanned, {done} decided"
        )
    if kept + dropped_total != scanned:
        raise RuntimeError(
            f"filter reconciliation failed: scanned={scanned}, kept={kept}, "
            f"dropped_total={dropped_total}"
        )
    refined_records, refined_version = _count_json_array(refined_tmp)
    # An empty array has no element to carry a version; that is a valid
    # all-rejected corpus, not a mismatch.
    if refined_records != kept or (refined_records and refined_version != version):
        raise RuntimeError(
            f"filter reconciliation failed for {refined_tmp}: {refined_records} "
            f"records written, {kept} kept"
        )
    filtered_lines = _count_jsonl_lines(filtered_tmp)
    if filtered_lines != scanned:
        raise RuntimeError(
            f"filter reconciliation failed for {filtered_tmp}: {filtered_lines} "
            f"verdict lines written, {scanned} scanned"
        )

    # Rename order is the crash contract: `refined.json` first, so the index
    # always reads a complete array even if the process dies between the two.
    os.replace(refined_tmp, out_paths.refined)
    durable._fsync_directory(out_paths.refined.parent)
    os.replace(filtered_tmp, out_paths.filtered)
    durable._fsync_directory(out_paths.filtered.parent)

    # Post-rename: the pair that is now on disk must reconcile, or the run
    # reports failure rather than leaving an inconsistent pair behind.
    verify_outputs(out_paths=out_paths)

    log.info(
        "filter complete",
        extra={"event": "filter_completed", "extra_data": {
            "stage": "filter",
            "scanned": scanned,
            "kept": kept,
            "dropped": dropped,
            "dropped_total": dropped_total,
            "filter_version": version,
            "filtered_out": out_paths.filtered,
            "refined_out": out_paths.refined,
        }},
    )
    return {
        "scanned": scanned,
        "kept": kept,
        "dropped": dict(dropped),
        "dropped_total": dropped_total,
        "filter_version": version,
        "input_sha256": manifest.get("input_sha256"),
    }
