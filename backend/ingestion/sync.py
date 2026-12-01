"""Incremental OAI-PMH sync: detect updates and withdrawals against the corpus.

Split out of `ingest.py`. This module owns the sync window, the pending journal
replay, and the write of the merged `documents.json`. It does not commit the
checkpoint: the checkpoint is returned to the caller and saved only after the
Chroma upserts and deletions succeed.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import settings
from .harvest import OAIRecordError, is_valid_record, record_to_item
from .journal import (
    _load_harvest_state, _write, _write_harvest_journal_snapshot,
)
from .paths import sync_pending_path, sync_state_path
from .reporting import _utc_now

log = logging.getLogger("aisen.ingest")


# ---- incremental OAI-PMH sync ----------------------------------------------
OAI_SYNC_OVERLAP = timedelta(days=2)
OAI_DAY_GRANULARITY = "YYYY-MM-DD"
OAI_SECOND_GRANULARITY = "YYYY-MM-DDThh:mm:ssZ"


def _merge_oai_changes(
    existing_items: list[dict],
    changes: dict[str, dict | None],
) -> tuple[list[dict], int, int]:
    """Apply changed records and tombstones to the current JSON corpus."""
    positions = {
        str(item.get("oai_identifier") or "").strip(): index
        for index, item in enumerate(existing_items)
    }
    merged = list(existing_items)
    added = 0
    removed: set[str] = set()
    for identifier, item in changes.items():
        position = positions.get(identifier)
        if item is None:
            if position is not None:
                removed.add(identifier)
            continue
        if position is None:
            merged.append(item)
            added += 1
        else:
            merged[position] = item
    if removed:
        merged = [
            item for item in merged
            if str(item.get("oai_identifier") or "").strip() not in removed
        ]
    return merged, added, len(removed)


def _parse_oai_datestamp(value: str, granularity: str) -> datetime:
    """Parse a datestamp using the granularity advertised by Identify."""
    if granularity == OAI_DAY_GRANULARITY:
        parsed = datetime.strptime(value, "%Y-%m-%d")
    elif granularity == OAI_SECOND_GRANULARITY:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    else:
        raise ValueError(f"Unsupported OAI-PMH granularity: {granularity!r}")
    return parsed.replace(tzinfo=timezone.utc)


def _format_oai_datestamp(value: datetime, granularity: str) -> str:
    """Format an aware datetime as the endpoint's advertised OAI datestamp."""
    if value.tzinfo is None:
        raise ValueError("OAI-PMH datestamps must be timezone-aware.")
    utc_value = value.astimezone(timezone.utc)
    if granularity == OAI_DAY_GRANULARITY:
        return utc_value.strftime("%Y-%m-%d")
    if granularity == OAI_SECOND_GRANULARITY:
        return utc_value.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    raise ValueError(f"Unsupported OAI-PMH granularity: {granularity!r}")


def incremental_harvest(
    endpoint: str | None = None,
    output: str | Path | None = None,
    temp_dir: str | Path | None = None,
    now: datetime | None = None,
    sickle_client=None,
    stats: dict | None = None,
) -> dict:
    """Harvest changed OAI records and merge them into the existing JSON corpus.

    The JSON file is replaced only after the complete date-filtered OAI stream
    has been consumed. The sync checkpoint is returned to the caller and must
    only be saved after Chroma upserts/deletions also succeed.
    """
    s = settings.get()
    endpoint = endpoint if endpoint is not None else s.oai_endpoint
    output = output if output is not None else s.ingest_json_path
    out = Path(output)
    try:
        existing_items = json.loads(out.read_text(encoding="utf-8"))
    except FileNotFoundError:
        existing_items = []
    if not isinstance(existing_items, list):
        raise ValueError(f"{output} must contain a JSON list of harvested records.")
    if not existing_items:
        raise ValueError(
            "documents.json has no baseline records. Run a full --all harvest "
            "and stable-ID index build before the first --sync."
        )

    positions: dict[str, int] = {}
    for position, item in enumerate(existing_items):
        if not isinstance(item, dict):
            raise ValueError(f"Record {position} in {output} is not a JSON object.")
        identifier = str(item.get("oai_identifier") or "").strip()
        if not identifier:
            raise ValueError(
                "Existing documents.json contains records without OAI identifiers. "
                "Run a full --all harvest and --index migration before --sync."
            )
        if identifier in positions:
            raise ValueError(
                f"Existing documents.json contains duplicate OAI identifier {identifier!r}."
            )
        positions[identifier] = position

    pending_file = sync_pending_path(temp_dir)
    if pending_file.exists():
        pending = _load_harvest_state(pending_file)
        if not pending or pending.get("endpoint") != endpoint:
            raise ValueError(
                "A pending OAI sync belongs to a different endpoint or is unreadable. "
                "Review TEMP_DIR/oai_sync_pending.json before continuing."
            )
        pending_changes = {
            entry["identifier"]: entry["item"]
            for entry in pending.get("changes", [])
        }
        merged, _, _ = _merge_oai_changes(existing_items, pending_changes)
        # The pending journal makes this operation replayable. Keep the harvest
        # journal synchronized before replacing documents.json; if either write
        # is interrupted, the pending changes are applied again on the next run.
        _write_harvest_journal_snapshot(merged, temp_dir)
        _write(out, json.dumps(merged, ensure_ascii=False, indent=2))
        result = dict(pending["result"])
        result["state"] = pending["state"]
        if stats is not None:
            stats.update(result)
            stats.pop("state", None)
            stats.pop("deleted_identifiers", None)
        log.info(
            "replayed pending incremental OAI sync",
            extra={"extra_data": {
                key: value for key, value in result.items()
                if key not in {"state", "deleted_identifiers"}
            }},
        )
        return result

    state_file = sync_state_path(temp_dir)
    previous_state = _load_harvest_state(state_file)
    from sickle import Sickle
    from sickle.oaiexceptions import NoRecordsMatch

    client = sickle_client or Sickle(endpoint)
    identify = client.Identify()
    granularity = str(getattr(identify, "granularity", "") or "")
    earliest = str(getattr(identify, "earliestDatestamp", "") or "")
    if granularity not in {OAI_DAY_GRANULARITY, OAI_SECOND_GRANULARITY}:
        raise ValueError(
            "OAI-PMH Identify returned an unsupported or missing granularity: "
            f"{granularity!r}"
        )
    if not earliest:
        raise ValueError("OAI-PMH Identify did not provide earliestDatestamp.")

    now_value = now or datetime.now(timezone.utc)
    if now_value.tzinfo is None:
        raise ValueError("The incremental harvest clock must be timezone-aware.")
    now_value = now_value.astimezone(timezone.utc).replace(microsecond=0)
    until = _format_oai_datestamp(now_value, granularity)
    earliest_at = _parse_oai_datestamp(earliest, granularity)
    from_at = earliest_at

    if previous_state:
        if previous_state.get("endpoint") != endpoint:
            raise ValueError(
                "The saved OAI sync state belongs to a different endpoint. "
                "Review TEMP_DIR/oai_sync_state.json before changing OAI_ENDPOINT."
            )
        previous_until = previous_state.get("last_until")
        if previous_state.get("granularity") == granularity and previous_until:
            last_until = _parse_oai_datestamp(previous_until, granularity)
            from_at = max(earliest_at, last_until - OAI_SYNC_OVERLAP)
        else:
            log.warning(
                "OAI datestamp granularity changed; restarting the date window "
                "from earliestDatestamp"
            )
    else:
        # The first sync follows a full baseline harvest. Starting at the
        # repository's earliest datestamp would re-list the entire corpus, so
        # anchor the initial window to the newest timestamp already represented
        # in documents.json and retain the same overlap used by later syncs.
        baseline_datestamps: list[datetime] = []
        for item in existing_items:
            value = str(item.get("oai_datestamp") or "").strip()
            if not value:
                continue
            try:
                baseline_datestamps.append(
                    _parse_oai_datestamp(value, granularity)
                )
            except ValueError:
                # A missing or older-format timestamp must not make the initial
                # sync unsafe. If no usable timestamps remain, use earliest.
                continue

        if baseline_datestamps:
            latest_baseline = max(baseline_datestamps)
            from_at = max(earliest_at, latest_baseline - OAI_SYNC_OVERLAP)
            log.info(
                "first OAI sync anchored to baseline datestamps",
                extra={"extra_data": {
                    "latest_baseline_datestamp": _format_oai_datestamp(
                        latest_baseline, granularity
                    ),
                    "from": _format_oai_datestamp(from_at, granularity),
                }},
            )
        else:
            log.warning(
                "baseline has no usable OAI datestamps; first OAI sync starts "
                "at earliestDatestamp"
            )

    if from_at > now_value:
        log.warning(
            "selected OAI sync start is ahead of the current clock; "
            "restarting from earliestDatestamp"
        )
        from_at = earliest_at
    if from_at > now_value:
        raise ValueError(
            "OAI-PMH earliestDatestamp is later than the current UTC clock."
        )

    from_stamp = _format_oai_datestamp(from_at, granularity)
    deleted_policy = str(getattr(identify, "deletedRecord", "") or "unknown")
    if deleted_policy.lower() == "no":
        log.warning(
            "OAI endpoint does not expose deleted-record headers; "
            "withdrawals cannot be detected through OAI-PMH"
        )

    changes: dict[str, dict | None] = {}
    skipped = 0
    tombstones = 0
    invalid = 0
    records_seen = 0
    records = client.ListRecords(
        **{
            "metadataPrefix": "oai_dc",
            "from": from_stamp,
            "until": until,
        }
    )

    try:
        for record in records:
            records_seen += 1
            try:
                header = getattr(record, "header", None)
                identifier = str(getattr(header, "identifier", "") or "").strip()
            except Exception as error:  # noqa: BLE001 - header must be trustworthy
                raise OAIRecordError(
                    "OAI_RECORD_BLOCKED: could not read the OAI record header: "
                    f"{type(error).__name__}: {error}"
                ) from error
            if not identifier:
                raise OAIRecordError(
                    "OAI_RECORD_BLOCKED: OAI-PMH returned a record without an "
                    "identifier; refusing to advance the sync checkpoint."
                )

            try:
                datestamp = str(getattr(header, "datestamp", "") or "")
                if not datestamp:
                    raise ValueError("missing datestamp")
                _parse_oai_datestamp(datestamp, granularity)
            except Exception as error:  # noqa: BLE001 - do not checkpoint past bad dates
                raise OAIRecordError(
                    f"OAI_RECORD_BLOCKED: record {identifier!r} has an invalid "
                    f"datestamp: {type(error).__name__}: {error}"
                ) from error

            if bool(getattr(record, "deleted", False)):
                changes[identifier] = None
                tombstones += 1
                continue

            try:
                metadata = record.metadata
                if not is_valid_record(metadata):
                    invalid += 1
                    skipped += 1
                    log.warning(
                        "incremental harvest skipped invalid record",
                        extra={"extra_data": {"identifier": identifier}},
                    )
                    continue
                item = record_to_item(
                    metadata,
                    oai_identifier=identifier,
                    oai_datestamp=datestamp,
                )
                old_position = positions.get(identifier)
                if old_position is None or existing_items[old_position] != item:
                    changes[identifier] = item
            except Exception as error:  # noqa: BLE001 - checkpoint must not pass a bad record
                raise OAIRecordError(
                    "OAI_RECORD_BLOCKED: could not process record {}: {}: {}".format(
                        identifier, type(error).__name__, error
                    )
                ) from error
    except NoRecordsMatch:
        log.info("incremental harvest found no matching OAI records")

    merged, added, removed_count = _merge_oai_changes(existing_items, changes)
    deleted_identifiers = sorted(
        identifier for identifier, item in changes.items() if item is None
    )
    next_state = {
        "endpoint": endpoint,
        "granularity": granularity,
        "last_until": until,
        "deleted_record_policy": deleted_policy,
        "updated_at": _utc_now(),
    }
    result = {
        "deleted_identifiers": deleted_identifiers,
        "records_seen": records_seen,
        "records_added": added,
        "records_removed": removed_count,
        "tombstones": tombstones,
        "invalid": invalid,
        "skipped": skipped,
        "from": from_stamp,
        "until": until,
        "granularity": granularity,
        "deleted_record_policy": deleted_policy,
        "documents": len(merged),
    }

    # Persist the exact change set before replacing either corpus file. If
    # anything fails later, the next run replays this journal without re-querying OAI.
    pending_payload = {
        "endpoint": endpoint,
        "state": next_state,
        "changes": [
            {"identifier": identifier, "item": item}
            for identifier, item in changes.items()
        ],
        "result": result,
    }
    _write(
        pending_file,
        json.dumps(pending_payload, ensure_ascii=False, indent=2) + "\n",
    )
    _write_harvest_journal_snapshot(merged, temp_dir)
    _write(out, json.dumps(merged, ensure_ascii=False, indent=2))

    result["state"] = next_state
    if stats is not None:
        stats.update(result)
        stats.pop("state", None)
        stats.pop("deleted_identifiers", None)
    log.info(
        "incremental harvest complete",
        extra={"extra_data": {
            key: value for key, value in result.items()
            if key not in {"state", "deleted_identifiers"}
        }},
    )
    return result
