"""Append the OAI-PMH 2.0 delta to the stage-1 artifact (`harvested.jsonl`).

The sync is a stage-1 operation, not an indexer. It refetches a date window,
writes every returned record to `TEMP_DIR/harvested.jsonl` as raw Dublin Core,
and advances the stage-1 watermark. Version resolution, filtering and embedding
belong to later stages and are not done here: a record that reappears is kept as
a new line, and `receipt_index` decides which copy is newest.

`OAIRecordError` still blocks the checkpoint: a record the sync cannot read must
not be skipped past, because the watermark would then never ask for it again.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from ..support import durable, settings
from ..harvest.client import OAIRecordError, _RepairingClient
from ..harvest.records import (
    STATE_SCHEMA, _dublin_core, _harvested_lines, _harvested_record,
)
from ..harvest.xml import _page_sha256
from ..journal import _load_harvest_state, _read_harvested
from ..support.paths import harvest_paths, pipeline_paths
from ..reporting import ProgressReporter, _utc_now
from .datestamps import (
    OAI_DAY_GRANULARITY, OAI_SECOND_GRANULARITY, _format_oai_datestamp,
    _granularity_unit, _latest_datestamp, _parse_oai_datestamp,
)
from .state import _hidden_edits, _resolve_from

log = logging.getLogger("aisen.ingest")


def incremental_harvest(
    endpoint: str | None = None,
    temp_dir: str | Path | None = None,
    now: datetime | None = None,
    sickle_client=None,
    stats: dict | None = None,
    full: bool = False,
) -> dict:
    """Append the OAI delta to `harvested.jsonl` (stage 1).

    `--sync` requests from the watermark minus one granularity unit and appends
    the returned records, numbering them from `max(receipt_index) + 1`.
    `--sync --full` requests the whole repository, replaces the file, renumbers
    from 0, and logs the count of records edited without a datestamp change.

    The file is replaced atomically (`_write` = temp file, fsync, rename) and
    the watermark is advanced only after that rename returns. A crash therefore
    leaves the old artifact and the old watermark intact, which makes the next
    run replay the same window instead of skipping it.
    """
    s = settings.get()
    endpoint = endpoint if endpoint is not None else s.oai_endpoint
    harvested_path = pipeline_paths(temp_dir).harvested
    state_path = harvest_paths(temp_dir)["state"]

    existing_items, read_summary = _read_harvested(harvested_path)
    if not existing_items and not full:
        raise ValueError(
            "harvested.jsonl has no baseline records. Run a full harvest (or "
            "the seed) before the first --sync."
        )

    state: dict | None = None
    if state_path.exists():
        state = _load_harvest_state(state_path)
        if not isinstance(state, dict):
            raise ValueError(
                f"harvest state {state_path} cannot be read: it is not valid "
                "JSON. Re-run with --fresh harvest: that discards the journal, "
                "the state, and the corpus rebuilt from the new harvest alone."
            )
        if state.get("schema") != STATE_SCHEMA:
            raise ValueError(
                f"harvest state {state_path} predates the harvested-v1 schema. "
                "Re-run with --fresh harvest: that discards the journal, the "
                "state, and the corpus rebuilt from the new harvest alone."
            )

    from sickle import Sickle
    from sickle.oaiexceptions import NoRecordsMatch

    if sickle_client is not None:
        client = sickle_client
    else:
        client = Sickle(endpoint, timeout=s.oai_request_timeout_seconds)
        if hasattr(client, "harvest") and hasattr(client, "iterator"):
            client = _RepairingClient(client)

    identify_progress = ProgressReporter(
        "sync", total=None, message="OAI Identify request progress"
    )
    with identify_progress.heartbeat(
        lambda: (0, {"request": "Identify"})
    ):
        identify = client.Identify()
    granularity = str(getattr(identify, "granularity", "") or "")
    earliest = str(getattr(identify, "earliestDatestamp", "") or "")
    if granularity not in {OAI_DAY_GRANULARITY, OAI_SECOND_GRANULARITY}:
        raise ValueError(
            "OAI-PMH 2.0 Identify returned an unsupported or missing granularity: "
            f"{granularity!r}"
        )
    if not earliest:
        raise ValueError("OAI-PMH 2.0 Identify did not provide earliestDatestamp.")
    earliest_at = _parse_oai_datestamp(earliest, granularity)

    now_value = now or datetime.now(timezone.utc)
    if now_value.tzinfo is None:
        raise ValueError("The incremental harvest clock must be timezone-aware.")
    now_value = now_value.astimezone(timezone.utc).replace(microsecond=0)

    if full:
        from_stamp = ""
        until = ""
        request_params = {"metadataPrefix": "oai_dc"}
    else:
        until = _format_oai_datestamp(now_value, granularity)
        from_at = _resolve_from(state, existing_items, granularity, earliest_at, endpoint)
        from_at = max(from_at, earliest_at)
        if from_at > now_value:
            log.warning(
                "selected OAI sync start is ahead of the current clock; "
                "restarting from earliestDatestamp",
                extra={"event": "oai_sync_window_restarted"},
            )
            from_at = earliest_at
        if from_at > now_value:
            raise ValueError(
                "OAI-PMH 2.0 earliestDatestamp is later than the current UTC clock."
            )
        from_stamp = _format_oai_datestamp(from_at, granularity)
        request_params = {
            "metadataPrefix": "oai_dc",
            "from": from_stamp,
            "until": until,
        }

    deleted_policy = str(getattr(identify, "deletedRecord", "") or "unknown")
    if deleted_policy.lower() == "no":
        log.warning(
            "OAI endpoint does not expose deleted-record headers; "
            "withdrawals cannot be detected through OAI-PMH 2.0",
            extra={"event": "oai_sync_deleted_record_headers_unavailable"},
        )

    delta: list[dict] = []
    seen_identifiers: set[str] = set()
    deleted_identifiers: list[str] = []
    records_seen = 0
    dropped: dict[str, int] = {"duplicate": 0}
    next_index = 0 if full else int(read_summary.get("max_receipt_index", -1)) + 1
    progress = ProgressReporter("sync", total=None, message="incremental harvest progress")

    def progress_snapshot() -> tuple[int, dict[str, object]]:
        return records_seen, {
            "kept": len(delta),
            "dropped": {key: value for key, value in dropped.items() if value},
            "dropped_total": sum(dropped.values()),
        }

    def report_progress() -> None:
        done, extra = progress_snapshot()
        progress.report(done, extra=extra)

    def blocked(reason: str, message: str, identifier: str | None = None) -> OAIRecordError:
        dropped[reason] = dropped.get(reason, 0) + 1
        counts = {key: value for key, value in dropped.items() if value}
        return OAIRecordError(
            message, records_seen=records_seen, dropped=counts,
            identifier=identifier, reason=reason,
        )

    # Sickle constructs the first response eagerly in ListRecords(); start the
    # heartbeat before calling it, not only around subsequent next().
    with progress.heartbeat(
        lambda: (records_seen, {**progress_snapshot()[1], "request": "ListRecords"})
    ):
        records = client.ListRecords(**request_params)
    records = progress.iterate(records, progress_snapshot)

    try:
        for record in records:
            records_seen += 1
            try:
                header = getattr(record, "header", None)
                identifier = str(getattr(header, "identifier", "") or "").strip()
            except Exception as error:  # noqa: BLE001 - header must be trustworthy
                raise blocked(
                    "invalid_header",
                    "OAI_RECORD_BLOCKED: could not read the OAI record header: "
                    f"{type(error).__name__}: {error}",
                ) from error
            if not identifier:
                raise blocked(
                    "missing_identifier",
                    "OAI_RECORD_BLOCKED: OAI-PMH 2.0 returned a record without an "
                    "identifier; refusing to advance the sync checkpoint.",
                )

            try:
                datestamp = str(getattr(header, "datestamp", "") or "")
                if not datestamp:
                    raise ValueError("missing datestamp")
                _parse_oai_datestamp(datestamp, granularity)
            except Exception as error:  # noqa: BLE001 - do not checkpoint past bad dates
                raise blocked(
                    "invalid_datestamp",
                    f"OAI_RECORD_BLOCKED: record {identifier!r} has an invalid "
                    f"datestamp: {type(error).__name__}: {error}",
                    identifier,
                ) from error

            if identifier in seen_identifiers:
                dropped["duplicate"] += 1
                report_progress()
                continue
            seen_identifiers.add(identifier)

            try:
                deleted = bool(getattr(record, "deleted", False))
                if deleted:
                    dc: dict = {}
                else:
                    metadata = record.metadata
                    if not isinstance(metadata, dict):
                        raise TypeError(
                            f"metadata is {type(metadata).__name__}, not a mapping"
                        )
                    dc = _dublin_core(metadata)
            except Exception as error:  # noqa: BLE001 - checkpoint must not pass a bad record
                raise blocked(
                    "parse_error",
                    "OAI_RECORD_BLOCKED: could not process record {}: {}: {}".format(
                        identifier, type(error).__name__, error
                    ),
                    identifier,
                ) from error

            delta.append(_harvested_record(
                oai_identifier=identifier,
                oai_datestamp=datestamp,
                deleted=deleted,
                sets=[str(value) for value in (getattr(header, "setSpecs", None) or [])],
                receipt_index=next_index,
                page_sha256=_page_sha256(records),
                dc=dc,
            ))
            next_index += 1
            if deleted:
                deleted_identifiers.append(identifier)
            report_progress()
    except NoRecordsMatch:
        log.info(
            "incremental harvest found no matching OAI records",
            extra={"event": "oai_sync_no_records_match"},
        )
    finally:
        records.close()

    if full:
        merged = delta
        hidden_edits = _hidden_edits(existing_items, delta)
        log.info(
            "OAI full sync compared dc hashes",
            extra={"event": "oai_sync_hidden_edits", "extra_data": {
                "changed_dc_unchanged_datestamp": hidden_edits,
                "records_compared": len(delta),
            }},
        )
    else:
        merged = existing_items + delta
        hidden_edits = None

    latest_delta = _latest_datestamp(delta, granularity)
    if latest_delta is not None:
        next_from_at = latest_delta - _granularity_unit(granularity)
        if not full:
            # Never move the window backwards because the endpoint returned an
            # older record inside it.
            next_from_at = max(next_from_at, from_at)
        next_from = _format_oai_datestamp(next_from_at, granularity)
    elif full:
        next_from = _format_oai_datestamp(earliest_at, granularity)
    else:
        next_from = from_stamp

    durable._atomic_write(harvested_path, _harvested_lines(merged))

    # Only now, with the rename durable, may the watermark move.
    next_state = dict(state or {})
    next_state.update({
        "schema": STATE_SCHEMA,
        "from": next_from,
        "from_granularity": granularity,
        "endpoint": endpoint,
        "updated_at": _utc_now(),
    })
    durable._atomic_write(state_path, json.dumps(next_state, indent=2) + "\n")

    dropped_final = {reason: count for reason, count in dropped.items() if count}
    records_kept = len(delta)
    result = {
        "deleted_identifiers": sorted(deleted_identifiers),
        "records_seen": records_seen,
        "scanned": records_seen,
        "records_kept": records_kept,
        "dropped": dropped_final,
        "dropped_total": sum(dropped_final.values()),
        "records_added": len(delta),
        "records_removed": len(deleted_identifiers),
        "tombstones": len(deleted_identifiers),
        "invalid": 0,
        "skipped": 0,
        "from": from_stamp,
        "until": until,
        "next_from": next_from,
        "granularity": granularity,
        "deleted_record_policy": deleted_policy,
        "documents": len(merged),
        "full": full,
        "hidden_edits": hidden_edits,
    }
    if stats is not None:
        stats.update(result)
        stats.pop("state", None)
        stats.pop("deleted_identifiers", None)
    log.info(
        "incremental harvest complete",
        extra={"event": "oai_sync_completed", "extra_data": {
            key: value for key, value in result.items()
            if key not in {"state", "deleted_identifiers"}
        }},
    )
    return result
