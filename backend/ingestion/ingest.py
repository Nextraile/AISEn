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
import hashlib
import json
import logging
import os
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

import chromadb
import numpy as np

from service.ranking import rank_results
from common.log import configure_logging
from common.config import SETTINGS
from common.device import resolve_device

log = logging.getLogger("aisen.ingest")

# Stored in document metadata when the repository has no date. It is data, not
# a message, and it is displayed to users, so it stays Indonesian.
UNKNOWN_DATE = "Tanggal tidak diketahui"
INDEX_ID_SCHEME = "oai-sha256-v1"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _format_duration(seconds: float) -> str:
    total = int(max(0.0, seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


class IngestLocked(RuntimeError):
    """Another ingest already holds the single-writer lock."""


class OAIRecordError(ValueError):
    """An OAI-PMH record is malformed, so the sync checkpoint must not advance."""


@contextmanager
def ingest_lock(path: Path | None = None) -> Iterator[None]:
    """Refuse to run two ingests against the same directory.

    The collection is rewritten in place (delete, then re-add), so two processes
    running at once interleave a delete with the other's inserts and the winne
    is undefined. That is worth a hard stop, not a warning.
    """
    lock_path = path or Path(SETTINGS.temp_dir) / ".ingest.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+", encoding="utf-8")

    try:
        import fcntl  # POSIX only; Docker and WSL both have it
    except ImportError:
        log.debug("fcntl unavailable on this platform; skipping the ingest lock")
        yield
        handle.close()
        return

    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        holder = lock_path.read_text(encoding="utf-8").strip()
        handle.close()
        raise IngestLocked(
            "another ingest is already running"
            + (f" ({holder})" if holder else "")
            + f"; wait for it to finish, or remove {lock_path} if it is stale"
        ) from None

    handle.seek(0)
    handle.truncate()
    handle.write(f"pid {os.getpid()} started {_utc_now()}")
    handle.flush()
    try:
        yield
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def _write_run_summary(
    *,
    status: str,
    stage: str,
    started_at: str,
    duration_s: float,
    counts: dict[str, object],
    error: str | None = None,
    resume_from: dict | None = None,
) -> None:
    """Record how the last run ended, next to the data it produced.

    A removed `--rm` container takes its logs with it; this file is what answers
    "did the last ingest work?" from the host or from `/ready`.

    `data/history.json` is append-only JSONL: one line per *successful* run, so
    a resumed harvest leaves a record of every run that moved the corpus
    forward instead of overwriting the previous one. Failures are logged and
    reported by the CLI but not appended — a failed run produced no data, and
    a half-written line must never be readable as a successful one.

    `/ready` reads the last line, so nothing else needs to change to keep its
    contract: same keys, same shape, one entry.
    """
    path = Path(SETTINGS.ingest_json_path).parent / "history.json"
    payload = {
        "status": status,
        "stage": stage,
        "started_at": started_at,
        "finished_at": _utc_now(),
        "duration_s": round(duration_s, 1),
        "records_harvested": counts.get("records"),
        "records_skipped": counts.get("skipped"),
        "documents_indexed": counts.get("documents"),
        # Rows inserted into the collection by this run. `documents_indexed` is
        # the collection size, which after an incremental run was mostly already
        # there; this is what the run actually added. `None` only for the stages
        # that insert no rows at all (harvest, query).
        "documents_added": counts.get("added"),
        "target": SETTINGS.ingest_target,
        "model": SETTINGS.model_name,
        # Which device actually encoded this run. `None` when the build was a
        # no-op: no model was loaded, so there is no device to name.
        "device": counts.get("device"),
        "collection": SETTINGS.collection_name,
        "error": error,
        # None on a run that started from scratch; otherwise what this run
        # inherited, so a short run in the history is explainable.
        "resume_from": resume_from,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    # Journal-first, fsync per entry: an interrupted append leaves at worst a
    # torn final line, and `read_history` drops an unparseable one.
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


# ---- helpers ---------------------------------------------------------------
def _as_list(value) -> list[str]:
    """OAI fields are usually lists, but tolerate a bare string/None.

    Empty entries are dropped. A record can carry an empty ``<dc:creator/>``,
    which arrives as ``None`` inside the list; ``", ".join(...)`` on that raises
    TypeError and aborts the whole index build.
    """
    if value is None:
        return []
    values = [value] if isinstance(value, str) else list(value)

    cleaned: list[str] = []
    for entry in values:
        text = "" if entry is None else str(entry).strip()
        if text:
            cleaned.append(text)
    return cleaned


def _first(value, default: str = "") -> str:
    values = _as_list(value)
    return values[0] if values else default


def _record_url(metadata: dict) -> str:
    """First `identifier` that looks like a URL (the record's own page or PDF)."""
    return next(
        (u for u in _as_list(metadata.get("identifier")) if "http" in u), ""
    )


def is_valid_record(metadata: dict) -> bool:
    """Skip administrative sheets and records without a real abstract."""
    if not metadata:
        return False
    title = _first(metadata.get("title"))
    description = _first(metadata.get("description"))
    administrative = (
        "penilaian sejawat" in title.lower() or "peer_review" in _record_url(metadata).lower()
    )
    return (
        bool(description)
        and len(description.strip()) > SETTINGS.min_description_chars
        and not administrative
    )


def record_to_item(
    metadata: dict,
    *,
    oai_identifier: str = "",
    oai_datestamp: str = "",
) -> dict:
    """Convert OAI metadata while retaining the repository's stable record identity."""
    return {
        "title": _first(metadata.get("title")),
        "creators": _as_list(metadata.get("creator")),
        "description": _first(metadata.get("description")),
        "url": _record_url(metadata),
        "date": _first(metadata.get("date"), UNKNOWN_DATE),
        "oai_identifier": oai_identifier,
        "oai_datestamp": oai_datestamp,
    }


def _default_records(endpoint: str, token: str | None = None) -> Iterable:
    """OAI-PMH record stream, optionally resumed from a `resumptionToken`."""
    from sickle import Sickle  # lazy: only harvesting needs this dependency

    params = {"metadataPrefix": "oai_dc"}
    if token:
        params["resumptionToken"] = token
    # `ignore_deleted=False` (sickle's default) is what the first full harvest
    # used: one page carries 39 headers flagged deleted that `is_valid_record`
    # then drops. Switching it changes page contents, so it is never inferred at
    # resume time — a resumed run must see the same stream the first one did.
    return Sickle(endpoint).ListRecords(**params)


def _resume_snapshot() -> dict | None:
    """What a run is about to inherit, or None if it starts from scratch.

    Read before the harvest stage runs, so the history entry says "resumed at
    200" instead of leaving the reader to infer it from a target of 500. Only
    the readable numbers are recorded: the cursor itself is an opaque, URL-
    encoded resume detail and would be noise in a history file.
    """
    paths = harvest_paths()
    try:
        records = sum(
            1
            for line in paths["journal"].read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    except OSError:
        return None
    if not records:
        return None
    state = _load_harvest_state(paths["state"]) or {}
    return {"records": records, "scanned": state.get("scanned")}


# ---- harvest state ---------------------------------------------------------
# Everything a resumed harvest needs lives in data/temp/. The final output stays
# data/documents.json so the index build and the docs keep pointing at one file.
def harvest_paths(temp_dir: str | Path | None = None) -> dict[str, Path]:
    """Locations of the harvest journal, its cursor, and the final output."""
    base = Path(temp_dir or SETTINGS.temp_dir)
    return {
        "journal": base / "harvest.jsonl",
        "state": base / "harvest_state.json",
        "output": Path(SETTINGS.ingest_json_path),
    }


_OAI_NS = "{http://www.openarchives.org/OAI/2.0/}"


def _page_cursor(stream) -> str | None:
    """The resumption token that names the page currently being consumed.

    `stream.resumption_token` is NOT this value. sickle stores the token of the
    *next* response before it yields the first record of the current one, so
    committing it skips a page on resume. Measured against the live endpoint:
    it read `offset=215` while records 108..214 of the `offset=108` page were
    still being handed out, and a resumed run then lost 12 records.

    The response's own `<request resumptionToken="...">` element names the page
    being read, which is exactly what a resume must send back. The first page is
    requested without a token, so the attribute is absent and the cursor is
    None: a crash there restarts from the top, which is correct and cheap.
    """
    xml = getattr(getattr(stream, "oai_response", None), "xml", None)
    if xml is None:
        return None
    request = xml.find(f"{_OAI_NS}request")
    if request is None:
        return None
    return request.attrib.get("resumptionToken") or None


def _page_record_count(stream) -> int | None:
    """How many records the response currently being consumed contains.

    `None` for an injected iterable, which has no OAI response behind it. That
    is what tells `harvest()` whether a page boundary can be trusted at all.
    """
    xml = getattr(getattr(stream, "oai_response", None), "xml", None)
    if xml is None:
        return None
    return len(xml.findall(f".//{_OAI_NS}record"))


def _atomic_write(path: Path, text: str) -> None:
    """Replace `path` in one step, so a crash never leaves it half-written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _load_harvest_state(path: Path) -> dict | None:
    """Read the cursor written by the previous page, or None on a fresh start."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _read_journal(path: Path) -> tuple[list[dict], set[str]]:
    """Rebuild the record list from the journal, dropping duplicated identifiers.

    A page is appended before the cursor advances, so an interrupted run can
    leave a page that the cursor will fetch again. Dedup by the OAI identifier
    makes replay harmless and keeps the document order identical.
    """
    items: list[dict] = []
    seen: set[str] = set()
    try:
        handle = path.open("r", encoding="utf-8")
    except OSError:
        return items, seen
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                # A torn final line from a hard kill: the cursor is authoritative.
                continue
            identifier = entry.pop("_identifier", "")
            if identifier and identifier in seen:
                continue
            if identifier:
                # Older journals kept the OAI identifier only in this private
                # field; restore it to the public harvest output on resume.
                entry.setdefault("oai_identifier", identifier)
            seen.add(identifier)
            items.append(entry)
    return items, seen


def _write_harvest_journal_snapshot(
    items: Sequence[dict],
    temp_dir: str | Path | None = None,
) -> None:
    """Compact the harvest journal to the corpus after an incremental sync.

    Sync can update and withdraw records independently of the harvest cursor.
    Keeping the journal in step prevents a later --harvest resume from restoring
    stale records or undoing those updates.
    """
    journal = harvest_paths(temp_dir)["journal"]
    lines: list[str] = []
    for position, item in enumerate(items):
        identifier = str(item.get("oai_identifier") or "").strip()
        if not identifier:
            raise ValueError(
                "Cannot snapshot the harvest journal: record at position "
                f"{position} has no OAI identifier."
            )
        payload = dict(item)
        payload["_identifier"] = identifier
        lines.append(json.dumps(payload, ensure_ascii=False))
    _atomic_write(journal, "".join(line + "\n" for line in lines))


def harvest(
    target: int = SETTINGS.ingest_target,
    endpoint: str = SETTINGS.oai_endpoint,
    output: str | Path = SETTINGS.ingest_json_path,
    records: Iterable | None = None,
    progress_every: int | None = None,
    fresh: bool = False,
    temp_dir: str | Path | None = None,
    stats: dict | None = None,
) -> list[dict]:
    """Collect `target` valid records and write them as JSON.

    The run is resumable. Every page is appended to `data/temp/harvest.jsonl`
    and fsynced, then the cursor of the page just read is stored in
    `data/temp/harvest_state.json`; an interrupted harvest therefore loses at
    most the page in flight and the next run continues from that cursor instead
    of re-fetching the corpus. Incremental sync compacts the journal to its
    merged corpus so a later harvest cannot restore stale pre-sync records.

    A record that cannot be parsed is skipped and logged, not fatal: one bad
    record must not throw away a stage that has already read 40,000 good ones.
    `stats`, when given, is filled with `skipped` and `scanned` so the run
    summary can report them.

    `records` is injectable for tests. An injected iterable has no OAI response
    behind it, so there is no cursor and no page boundary: everything is
    flushed once at the end.
    """
    if target < 1:
        raise ValueError(f"--target must be >= 1 (got {target})")

    every = progress_every or SETTINGS.progress_every
    paths = harvest_paths(temp_dir)
    journal, state_path, out = paths["journal"], paths["state"], Path(output)

    if fresh:
        discarded, _ = _read_journal(journal) if journal.exists() else ([], set())
        for path in (journal, state_path):
            path.unlink(missing_ok=True)
        if discarded:
            log.info(
                "harvest journal discarded",
                extra={"extra_data": {"records": len(discarded)}},
            )

    items, seen = _read_journal(journal)
    state = _load_harvest_state(state_path) or {}
    token = state.get("next_token") or None
    scanned = int(state.get("scanned") or 0)
    resumed_at = len(items)
    skipped = 0

    if resumed_at:
        log.info(
            "harvest resume",
            extra={"extra_data": {
                "valid": resumed_at,
                "target": target,
                "token": token or "-",
            }},
        )

    if len(items) >= target:
        # The journal may predate OAI identity fields in documents.json. Always
        # refresh the output from the journal, even when the target is already met.
        _atomic_write(out, json.dumps(items, ensure_ascii=False, indent=2))
        log.info(
            "harvest complete",
            extra={"extra_data": {
                "valid": len(items),
                "scanned": scanned,
                "skipped": skipped,
                "resumed_from": resumed_at,
                "out": out,
            }},
        )
        if stats is not None:
            stats.update({"scanned": scanned, "skipped": skipped})
        return items

    journal.parent.mkdir(parents=True, exist_ok=True)
    stream = records if records is not None else _default_records(endpoint, token)

    from sickle.oaiexceptions import NoRecordsMatch

    # The harvester walks one page at a time so a page can be committed before
    # the next request. With an injected iterable there is no page boundary to
    # commit at, which is why `records` is only used by tests.
    page: list[tuple[str, dict]] = []

    def commit_page(scanned_so_far: int) -> None:
        """Append the buffered page, fsync it, then move the cursor."""
        if not page:
            return
        # Journal first: if the process dies between the two writes the next run
        # refetches this page and dedups it, which is recoverable. The opposite
        # order would skip records permanently.
        with journal.open("a", encoding="utf-8") as handle:
            for identifier, item in page:
                payload = dict(item)
                payload["_identifier"] = identifier
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        page.clear()
        _atomic_write(out, json.dumps(items, ensure_ascii=False, indent=2))
        _atomic_write(
            state_path,
            json.dumps(
                {
                    "next_token": _page_cursor(stream),
                    "valid": len(items),
                    "scanned": scanned_so_far,
                    "target": target,
                    "endpoint": endpoint,
                    "updated_at": _utc_now(),
                },
                indent=2,
            )
            + "\n",
        )

    try:
        iterator = iter(stream)
        while True:
            try:
                record = next(iterator)
            except StopIteration:
                break
            except NoRecordsMatch:
                # The repository answers an exhausted offset with an <error>.
                log.info("harvest reached the end of the list")
                break

            scanned += 1
            try:
                metadata = record.metadata
            except AttributeError:
                continue  # a deleted record carries no metadata: not an error

            header = getattr(record, "header", None)
            identifier = getattr(header, "identifier", "") or ""
            datestamp = getattr(header, "datestamp", "") or ""

            # Both the filter and the mapping read fields that a broken record
            # can leave malformed (a non-list <dc:creator>, a value that is not
            # a string), so both are guarded: one bad record must not abort a
            # 48k-record harvest. Skipping is safe because the cursor is
            # page-granular, so the record will not be fetched again; the
            # warning is the only trace, which is why it carries the identifier.
            try:
                if not is_valid_record(metadata):
                    continue
                item = record_to_item(
                    metadata,
                    oai_identifier=identifier,
                    oai_datestamp=datestamp,
                )
            except Exception as error:  # noqa: BLE001 - any failure is one bad record
                skipped += 1
                log.warning(
                    "harvest skipped record",
                    extra={"extra_data": {
                        "id": identifier or "-",
                        "reason": "{}: {}".format(type(error).__name__, error),
                    }},
                )
                continue

            if identifier and identifier in seen:
                continue

            if identifier:
                seen.add(identifier)

            items.append(item)
            page.append((identifier, items[-1]))

            if len(items) % every == 0:
                log.info(
                    "harvesting",
                    extra={"extra_data": {"valid": len(items), "scanned": scanned}},
                )
            if len(items) >= target:
                break
            # Commit when the response that produced the buffered records has
            # been fully consumed. `_page_cursor` is None for an injected
            # iterable, so tests fall through to the single flush in `finally`.
            records_in_page = _page_record_count(stream)
            if records_in_page is not None and len(page) >= records_in_page:
                commit_page(scanned)
    finally:
        commit_page(scanned)

    _atomic_write(out, json.dumps(items, ensure_ascii=False, indent=2))

    log.info(
        "harvest complete",
        extra={"extra_data": {
            "valid": len(items),
            "scanned": scanned,
            "skipped": skipped,
            "resumed_from": resumed_at,
            "out": out,
        }},
    )
    if stats is not None:
        stats.update({"scanned": scanned, "skipped": skipped})
    return items


# ---- incremental OAI-PMH sync ----------------------------------------------
OAI_SYNC_OVERLAP = timedelta(days=2)
OAI_DAY_GRANULARITY = "YYYY-MM-DD"
OAI_SECOND_GRANULARITY = "YYYY-MM-DDThh:mm:ssZ"


def sync_state_path(temp_dir: str | Path | None = None) -> Path:
    """Where the last fully applied incremental OAI sync is recorded."""
    return Path(temp_dir or SETTINGS.temp_dir) / "oai_sync_state.json"


def sync_pending_path(temp_dir: str | Path | None = None) -> Path:
    """Durable changes waiting for their Chroma updates and checkpoint commit."""
    return Path(temp_dir or SETTINGS.temp_dir) / "oai_sync_pending.json"


def _validate_sync_paths(json_path: str | Path, db_path: str | Path) -> None:
    """Keep one shared sync checkpoint bound to its configured corpus and DB.

    The checkpoint and pending journal live under SETTINGS.temp_dir, so allowing
    per-run JSON/Chroma overrides would let one corpus advance another corpus's
    watermark. Refuse those overrides until sync state is scoped per target.
    """
    configured_json = Path(SETTINGS.ingest_json_path).expanduser().resolve()
    requested_json = Path(json_path).expanduser().resolve()
    configured_db = Path(SETTINGS.db_path).expanduser().resolve()
    requested_db = Path(db_path).expanduser().resolve()

    if requested_json != configured_json or requested_db != configured_db:
        raise ValueError(
            "--sync must use the configured INGEST_JSON_PATH and CHROMA_DB_PATH "
            "because its checkpoint and pending journal are shared under TEMP_DIR. "
            "Remove --json/--db overrides or change the environment settings "
            "before running --sync."
        )


def sync_failure_path() -> Path:
    """Where the most recent blocked OAI sync is exposed to the API watcher."""
    return Path(SETTINGS.ingest_json_path).parent / "oai_sync_failure.json"


def _write_sync_failure(error: OAIRecordError) -> None:
    """Persist a blocked-record marker without pretending the corpus advanced."""
    payload = {
        "status": "blocked",
        "kind": "oai_record",
        "error_type": type(error).__name__,
        "error": str(error),
        "occurred_at": _utc_now(),
    }
    path = sync_failure_path()
    _atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _clear_sync_failure() -> None:
    """Clear the previous alert only after a complete sync commits successfully."""
    sync_failure_path().unlink(missing_ok=True)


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
    endpoint: str = SETTINGS.oai_endpoint,
    output: str | Path = SETTINGS.ingest_json_path,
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
        _atomic_write(out, json.dumps(merged, ensure_ascii=False, indent=2))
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
    _atomic_write(
        pending_file,
        json.dumps(pending_payload, ensure_ascii=False, indent=2) + "\n",
    )
    _write_harvest_journal_snapshot(merged, temp_dir)
    _atomic_write(out, json.dumps(merged, ensure_ascii=False, indent=2))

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


def save_incremental_sync_state(
    state: dict,
    temp_dir: str | Path | None = None,
) -> None:
    """Commit the OAI checkpoint after the JSON and Chroma stores both succeed."""
    path = sync_state_path(temp_dir)
    _atomic_write(path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    sync_pending_path(temp_dir).unlink(missing_ok=True)


def reset_incremental_sync_state(
    temp_dir: str | Path | None = None,
) -> None:
    """Discard sync watermarks after a successful full harvest and index rebuild."""
    sync_pending_path(temp_dir).unlink(missing_ok=True)
    sync_state_path(temp_dir).unlink(missing_ok=True)


def delete_index_records(
    oai_identifiers: Sequence[str],
    db_path: str = SETTINGS.db_path,
    client=None,
) -> int:
    """Remove explicitly withdrawn/invalid OAI records from the stable-ID index."""
    identifiers = sorted({str(value).strip() for value in oai_identifiers if str(value).strip()})
    if not identifiers:
        return 0

    client = client or chromadb.PersistentClient(path=db_path)
    try:
        collection = client.get_collection(name=SETTINGS.collection_name)
    except chromadb.errors.NotFoundError:
        return 0
    metadata = collection.metadata or {}
    if metadata.get("id_scheme") != INDEX_ID_SCHEME:
        raise ValueError(
            "Chroma collection still uses positional IDs; run --index once "
            "before deleting records with --sync."
        )
    if metadata.get("embedding_model") != SETTINGS.model_name:
        raise ValueError(
            "Chroma collection uses a different embedding model; run --index "
            "before deleting records with --sync."
        )

    ids = [
        _record_id({"oai_identifier": identifier})
        for identifier in identifiers
    ]
    existing = collection.get(ids=ids, include=[])
    present_ids = existing.get("ids", [])
    if present_ids:
        collection.delete(ids=present_ids)
    return len(present_ids)




# ---- index -----------------------------------------------------------------
def index_state_path(temp_dir: str | Path | None = None) -> Path:
    """Where an interrupted index build leaves its phase marker and count."""
    return Path(temp_dir or SETTINGS.temp_dir) / "index_state.json"


def _record_id(item: dict) -> str:
    """Return a stable Chroma ID from an OAI identifier or document URL.

    Records without either stable identity are rejected; list position must
    never determine a persistent index ID.
    """
    identifier = str(item.get("oai_identifier") or "").strip()
    url = str(item.get("url") or "").strip()
    if identifier:
        identity = f"oai:{identifier}"
    elif url:
        identity = f"url:{url}"
    else:
        raise ValueError(
            "Cannot create a stable record ID: record has no OAI identifier "
            "or document URL."
        )
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return f"record_{digest}"


def _index_payload(item: dict) -> tuple[str, dict]:
    """Build the exact text and Chroma metadata for one harvested record."""
    document = f"{item['title']}. {item['description']}"
    metadata = {
        "title": item["title"],
        "creators": ", ".join(_as_list(item.get("creators"))),
        "url": item.get("url", ""),
        "description": item["description"],
        "date": _first(item.get("date"), UNKNOWN_DATE),
        "oai_identifier": str(item.get("oai_identifier") or ""),
        "oai_datestamp": str(item.get("oai_datestamp") or ""),
    }
    metadata["content_hash"] = hashlib.sha256(
        document.encode("utf-8")
    ).hexdigest()
    fingerprint_input = json.dumps(
        {"document": document, "metadata": metadata},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    metadata["record_hash"] = hashlib.sha256(
        fingerprint_input.encode("utf-8")
    ).hexdigest()
    return document, metadata


def _corpus_fingerprint(documents: Sequence[str]) -> str:
    """Fingerprint an ordered sequence of stable record IDs and record hashes.

    NUL separators prevent adjacent values from becoming ambiguous. The caller
    includes each source ID and its content/metadata hash, so metadata-only
    changes invalidate a partial full-index build.
    """
    digest = hashlib.sha256()
    for text in documents:
        digest.update(text.encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()


def _load_index_state(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_index_state(path: Path, payload: dict) -> None:
    _atomic_write(path, json.dumps(payload, indent=2) + "\n")


def _resumable_stored_ids(
    client,
    *,
    fingerprint: str,
    state: dict | None,
    fresh: bool,
    model_name: str,
) -> set[str]:
    """The ids already in the collection, if this build may continue from them.

    Returns an empty set when the collection must be rebuilt from scratch, and
    in that case also deletes it, so the caller only has to add what it is
    told is missing. Resuming is legitimate only when a previous build of the
    *same* corpus with the *same* model was interrupted: any other state means
    the collection is a complete answer to a different question.
    """
    if fresh or state is None or state.get("phase") != "building":
        try:
            client.delete_collection(name=SETTINGS.collection_name)
        except chromadb.errors.NotFoundError:
            pass  # first build: there is nothing to replace
        return set()

    if state.get("fingerprint") != fingerprint or state.get("model") != model_name:
        log.info(
            "index restart",
            extra={"extra_data": {
                "reason": "corpus or model changed since the partial build",
                "started_with": state.get("fingerprint"),
                "now": fingerprint,
            }},
        )
        try:
            client.delete_collection(name=SETTINGS.collection_name)
        except chromadb.errors.NotFoundError:
            pass
        return set()

    collection = client.get_or_create_collection(
        name=SETTINGS.collection_name,
        metadata={
            "hnsw:space": "cosine",
            "embedding_model": SETTINGS.model_name,
            "id_scheme": INDEX_ID_SCHEME,
            "corpus_hash": fingerprint,
        },
    )
    stored = set(collection.get(include=[])["ids"])
    log.info(
        "index resume",
        extra={"extra_data": {
            "stored": len(stored),
            "target": state.get("target"),
        }},
    )
    return stored


def _existing_collection(client):
    """The collection if it is already there, else `None`.

    Reading it back is not the same as `get_or_create_collection`: asking for
    the metadata must not create an empty collection as a side effect, or a
    first build would look like it had something to resume from.
    """
    try:
        return client.get_collection(name=SETTINGS.collection_name)
    except chromadb.errors.NotFoundError:
        return None


def _encode_in_chunks(
    model,
    documents: Sequence[str],
    chunk_size: int | None = None,
    cache_path: Path | None = None,
) -> list[list[float]]:
    """Embed `documents` in chunks, logging after each one.

    A single `model.encode(...)` over ~48k abstracts is tens of minutes with no
    output, which is indistinguishable from a hang. Encoding in chunks also
    bounds peak memory: the full matrix as Python floats is hundreds of MB.

    Encoding is the longest stage and the one worth resuming, so a build may
    pass `cache_path`: finished chunks are appended there (see `_append_vectors`)
    and a rerun skips straight past them. The cache is keyed by caller to one
    corpus and one model, and it is deleted once the rows are in the collection.
    """
    total = len(documents)
    size = max(1, chunk_size or SETTINGS.embed_chunk_size)
    vectors: list[list[float]] = []
    started = time.monotonic()

    for start in range(0, total, size):
        chunk = list(documents[start : start + size])
        vectors.extend(
            model.encode(
                chunk,
                batch_size=SETTINGS.embed_batch_size,
                show_progress_bar=False,
            ).tolist()
        )
        if cache_path is not None:
            _append_vectors(cache_path, vectors[len(vectors) - len(chunk) :])
        done = len(vectors)
        elapsed = time.monotonic() - started
        rate = done / elapsed if elapsed > 0 else 0.0
        eta = (total - done) / rate if rate > 0 else 0.0
        log.info(
            "embedding",
            extra={"extra_data": {
                "done": "{}/{}".format(done, total),
                "pct": "{:.0f}%".format(100.0 * done / total),
                "rate": "{:.1f}/s".format(rate),
                "eta": _format_duration(eta),
            }},
        )

    return vectors


def _append_vectors(cache_path: Path, rows: Sequence[Sequence[float]]) -> None:
    """Append embedded rows to the binary cache, readable by row count alone.

    `float32` is what the model produces anyway, and the row length is stored
    once so a resumed run can tell how many rows survived a kill: a partial
    tail is truncated to the last whole row rather than reused as a vector.
    """
    width = len(rows[0]) if rows else 0
    if not width:
        return
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    header = cache_path.parent / (cache_path.name + ".width")
    if not header.exists():
        header.write_text(str(width), encoding="utf-8")
    matrix = np.asarray(rows, dtype=np.float32)
    with cache_path.open("ab") as handle:
        handle.write(matrix.tobytes())
        handle.flush()
        os.fsync(handle.fileno())


def _cached_vectors(cache_path: Path, expected_rows: int) -> list[list[float]]:
    """Read the rows that reached the disk, dropping any partial tail row."""
    try:
        width = int((cache_path.parent / (cache_path.name + ".width")).read_text())
        raw = np.fromfile(cache_path, dtype=np.float32)
    except (OSError, ValueError):
        return []
    if not width or raw.size < width:
        return []
    rows = int(raw.size // width)
    if rows > expected_rows:
        rows = expected_rows
    return raw[: rows * width].reshape(rows, width).tolist()


def _clear_vectors(cache_path: Path) -> None:
    cache_path.unlink(missing_ok=True)
    (cache_path.parent / (cache_path.name + ".width")).unlink(missing_ok=True)


def build_index(
    json_path: str | Path = SETTINGS.ingest_json_path,
    db_path: str = SETTINGS.db_path,
    batch_size: int = SETTINGS.insert_batch_size,
    model=None,
    client=None,
    embed_chunk_size: int | None = None,
    fresh: bool = False,
    temp_dir: str | Path | None = None,
    stats: dict | None = None,
) -> int:
    """(Re)build the Chroma collection from the harvested JSON.

    Resumable, in two phases recorded in `data/temp/index_state.json`:

    * `encoding` -- the vectors are being produced. Finished chunks are kept in
      `data/temp/index_vectors.npy`, so an interrupted embedding run continues
      from the last complete chunk instead of starting the model again;
    * `building` -- the vectors are being inserted. Rows already in the
      collection are read back and skipped, so an interrupted insert resumes
      without re-embedding anything.

    A resume is only allowed when the state names the same ordered set of
    stable record IDs and metadata hashes, and the same model. Anything else --
    including `--fresh` -- deletes the collection and starts over, preventing
    vectors cached for one harvest from being attached to another record.

    A completed build leaves no resume state behind, so the collection's own
    `corpus_hash` metadata answers "which corpus is in here". When it matches
    and the row count is the whole corpus, the build returns without loading
    the model at all: re-harvesting unchanged data no longer re-embeds 48k
    abstracts.

    `model` and `client` are injectable for tests. `stats`, when given, receives
    `device`, the concrete device the model was loaded on, so the run summary
    can record whether an encode took three minutes or forty.
    """
    source = Path(json_path)
    data = json.loads(source.read_text(encoding="utf-8"))
    if not data:
        raise ValueError(f"{json_path} is empty: run --harvest first")

    model_name = SETTINGS.model_name
    state_path = index_state_path(temp_dir)
    cache_path = state_path.parent / "index_vectors.npy"

    documents, metadatas, ids = [], [], []
    for idx, item in enumerate(data):
        document, metadata = _index_payload(item)
        documents.append(document)
        metadatas.append(metadata)
        ids.append(_record_id(item))

    if len(set(ids)) != len(ids):
        raise ValueError(
            "Harvest contains duplicate stable record identifiers; "
            "refusing to index ambiguous OAI records."
        )

    # Built once, then both hashed and embedded: `documents` is exactly what the
    # vectors are computed from, and the fingerprint only needs that.
    fingerprint = _corpus_fingerprint([
        f"{record_id}:{metadata['record_hash']}"
        for record_id, metadata in zip(ids, metadatas)
    ])

    previous = None if fresh else _load_index_state(state_path)
    if fresh:
        _clear_vectors(cache_path)
        state_path.unlink(missing_ok=True)

    document_count = len(ids)

    # Phase 2 decides what still has to happen, so ask it before encoding: on a
    # `building`-phase resume the rows already in the collection never need a
    # vector again, and encoding them would waste the longest stage.
    client = client or chromadb.PersistentClient(path=db_path)

    # A finished build leaves no resume state, only the collection, so the
    # durable record of "which corpus is in here" is the collection's own
    # metadata. Same corpus and the same row count means there is nothing to do
    # at all: the expensive stage is skipped without loading the model.
    collection = _existing_collection(client)
    # Chroma returns `None` metadata for a collection created without any.
    metadata = (collection.metadata if collection is not None else None) or {}
    if (
        collection is not None
        and not fresh
        and metadata.get("hnsw:space") == "cosine"
        and metadata.get("embedding_model") == model_name
        and metadata.get("id_scheme") == INDEX_ID_SCHEME
        and metadata.get("corpus_hash") == fingerprint
        and collection.count() == document_count
    ):
        log.info(
            "index up to date",
            extra={"extra_data": {"documents": document_count}},
        )
        # A crashed build can leave resume state behind while the collection
        # already matches; drop it so a later run cannot resume against a
        # build that is in fact complete.
        _clear_vectors(cache_path)
        state_path.unlink(missing_ok=True)
        if stats is not None:
            stats["added"] = 0
        return document_count

    stored = _resumable_stored_ids(
        client,
        fingerprint=fingerprint,
        state=previous,
        fresh=fresh,
        model_name=model_name,
    )
    todo = [index for index, doc_id in enumerate(ids) if doc_id not in stored]
    # `todo` is exactly the set of rows this run inserts into the collection, so
    # it is what `documents_added` reports. Rows served from the vector cache are
    # still inserted, so this counts them too -- which is why it is not
    # `len(wanted)`.
    if stats is not None:
        stats["added"] = len(todo)

    log.info(
        "embedding",
        extra={"extra_data": {
            "documents": len(todo),
            "chunk": embed_chunk_size or SETTINGS.embed_chunk_size,
            "batch": SETTINGS.embed_batch_size,
        }},
    )

    # The vector cache is valid whenever it was written for this exact ordered
    # record set and model. Its rows align with this build's ordered ID list;
    # the fingerprint prevents vectors from another harvest being reused.
    cached: list[list[float]] = []
    state_matches = previous is not None and (
        previous.get("fingerprint"),
        previous.get("model"),
    ) == (fingerprint, model_name)
    if state_matches:
        cached = _cached_vectors(cache_path, document_count)
        if cached:
            log.info(
                "embed resume",
                extra={"extra_data": {
                    "cached": len(cached),
                    "of": document_count,
                }},
            )
    else:
        _clear_vectors(cache_path)

    # `device` is only known when this run loads the model, so it starts unset:
    # a caller that passes `model` in (the tests do) leaves it as None.
    device: str | None = None
    if model is None:
        from sentence_transformers import SentenceTransformer

        device = resolve_device(SETTINGS.embed_device)
        if stats is not None:
            stats["device"] = device
        log.info(
            "embedding device",
            extra={"extra_data": {
                "requested": SETTINGS.embed_device,
                "device": device,
            }},
        )
        model = SentenceTransformer(model_name, device=device)

    # Phase 1: produce the vectors that are still missing.
    #
    # The cache always holds a prefix of the corpus (`doc_0`, `doc_1`, ...), so
    # it composes with `todo`: rows in the cache but already stored are dropped,
    # and rows past the cache are encoded. That keeps one rule for both kinds of
    # resume instead of two.
    cached_rows = len(cached)
    vectors: dict[int, list[float]] = {
        index: cached[index] for index in todo if index < cached_rows
    }
    wanted = [index for index in todo if index >= cached_rows]

    if wanted:
        _write_index_state(
            state_path,
            {
                "phase": "encoding",
                "fingerprint": fingerprint,
                "model": model_name,
                "target": document_count,
                "updated_at": _utc_now(),
            },
        )
        encoded = _encode_in_chunks(
            model, [documents[index] for index in wanted], embed_chunk_size, cache_path
        )
        vectors.update(dict(zip(wanted, encoded)))
    embeddings = vectors

    # Phase 2: insert. Creating the collection is done before the phase is
    # recorded, so a crash between the two reads as "nothing to resume from"
    # rather than as a build whose rows are claimed to exist.
    collection_metadata = {
        "hnsw:space": "cosine",
        "embedding_model": model_name,
        "id_scheme": INDEX_ID_SCHEME,
        "corpus_hash": fingerprint,
    }
    # Which device created this collection. Only known when this run loaded the
    # model, and only recorded on the build that creates the collection:
    # `get_or_create` leaves an existing collection's metadata alone.
    if device:
        collection_metadata["build_device"] = device
    collection = client.get_or_create_collection(
        name=SETTINGS.collection_name,
        metadata=collection_metadata,
    )
    _write_index_state(
        state_path,
        {
            "phase": "building",
            "fingerprint": fingerprint,
            "model": model_name,
            "target": document_count,
            "updated_at": _utc_now(),
        },
    )

    if stored:
        log.info(
            "index resume",
            extra={"extra_data": {"stored": len(stored), "remaining": len(todo)}},
        )

    for start in range(0, len(todo), batch_size):
        window = todo[start : start + batch_size]
        collection.add(
            ids=[ids[index] for index in window],
            embeddings=[embeddings[index] for index in window],
            metadatas=[metadatas[index] for index in window],
            documents=[documents[index] for index in window],
        )
        log.info(
            "storing",
            extra={"extra_data": {"done": "{}/{}".format(len(stored) + start + len(window), document_count)}},
        )

    total = collection.count()
    # The corpus is in the collection now: the cache and the marker have done
    # their job, and leaving them behind would let a later run resume against a
    # build that already finished.
    _clear_vectors(cache_path)
    state_path.unlink(missing_ok=True)
    log.info("index complete", extra={"extra_data": {"documents": total, "metadata": collection.metadata}})
    return total


def upsert_index(
    json_path: str | Path = SETTINGS.ingest_json_path,
    db_path: str = SETTINGS.db_path,
    batch_size: int = SETTINGS.insert_batch_size,
    model=None,
    client=None,
    embed_chunk_size: int | None = None,
    stats: dict | None = None,
) -> int:
    """Update only records whose text or searchable metadata has changed.

    This incremental indexing path requires a collection created with the
    stable-ID scheme; an older positional-ID collection must first go through
    one full `--index` rebuild.
    """
    data = json.loads(Path(json_path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"{json_path} must contain a JSON list of records.")

    model_name = SETTINGS.model_name
    client = client or chromadb.PersistentClient(path=db_path)
    collection = _existing_collection(client)
    if collection is None:
        raise ValueError(
            "Chroma collection does not exist; run --index to build the "
            "stable-ID collection before using --upsert or --sync."
        )
    collection_metadata = collection.metadata or {}
    if collection_metadata.get("embedding_model") != model_name:
        raise ValueError(
            "Chroma collection uses a different embedding model; run --index "
            "to rebuild it before using --upsert."
        )
    if collection_metadata.get("id_scheme") != INDEX_ID_SCHEME:
        raise ValueError(
            "Chroma collection still uses positional IDs; run --index once "
            "to migrate it to stable OAI record IDs before using --upsert."
        )
    if collection_metadata.get("hnsw:space") != "cosine":
        raise ValueError(
            "Chroma collection is not configured for cosine distance; run --index."
        )

    prepared: list[tuple[str, str, dict]] = []
    seen: set[str] = set()
    for position, item in enumerate(data):
        document, metadata = _index_payload(item)
        record_id = _record_id(item)
        if record_id in seen:
            raise ValueError(
                "Harvest contains duplicate stable record identifiers; "
                "refusing to upsert ambiguous OAI records."
            )
        seen.add(record_id)
        prepared.append((record_id, document, metadata))

    corpus_fingerprint = _corpus_fingerprint([
        f"{record_id}:{metadata['record_hash']}"
        for record_id, _, metadata in prepared
    ])

    changed: list[tuple[str, str, dict]] = []
    metadata_only: list[tuple[str, dict]] = []
    unchanged = 0
    added = 0
    for start in range(0, len(prepared), batch_size):
        window = prepared[start : start + batch_size]
        existing = collection.get(
            ids=[record_id for record_id, _, _ in window],
            include=["metadatas"],
        )
        stored = dict(zip(existing.get("ids", []), existing.get("metadatas", [])))
        for record_id, document, metadata in window:
            previous = stored.get(record_id) or {}
            if previous.get("record_hash") == metadata["record_hash"]:
                unchanged += 1
            elif previous.get("content_hash") == metadata["content_hash"]:
                metadata_only.append((record_id, metadata))
            else:
                # `stored` is the truth for "not there before": `previous`
                # collapses absent records and present-but-empty metadata.
                if record_id not in stored:
                    added += 1
                changed.append((record_id, document, metadata))

    for start in range(0, len(metadata_only), batch_size):
        window = metadata_only[start : start + batch_size]
        collection.update(
            ids=[record_id for record_id, _ in window],
            metadatas=[metadata for _, metadata in window],
        )

    if changed:
        if model is None:
            from sentence_transformers import SentenceTransformer

            device = resolve_device(SETTINGS.embed_device)
            if stats is not None:
                stats["device"] = device
            log.info(
                "embedding device",
                extra={"extra_data": {
                    "requested": SETTINGS.embed_device,
                    "device": device,
                }},
            )
            model = SentenceTransformer(model_name, device=device)

        vectors = _encode_in_chunks(
            model,
            [document for _, document, _ in changed],
            chunk_size=embed_chunk_size,
        )
        for start in range(0, len(changed), batch_size):
            window = changed[start : start + batch_size]
            collection.upsert(
                ids=[record_id for record_id, _, _ in window],
                embeddings=vectors[start : start + len(window)],
                metadatas=[metadata for _, _, metadata in window],
                documents=[document for _, document, _ in window],
            )

    # Keep the full-index fast path accurate after an incremental update.
    # This is written only after every metadata/vector operation has succeeded.
    collection.modify(metadata={
        **collection_metadata,
        "corpus_hash": corpus_fingerprint,
    })

    if stats is not None:
        stats.update({
            "updated": len(changed) + len(metadata_only),
            "reembedded": len(changed),
            "metadata_updated": len(metadata_only),
            "unchanged": unchanged,
            "added": added,
            "documents": collection.count(),
        })
    log.info(
        "index upsert complete",
        extra={"extra_data": {
            "updated": len(changed) + len(metadata_only),
            "reembedded": len(changed),
            "metadata_updated": len(metadata_only),
            "unchanged": unchanged,
            "added": added,
            "documents": collection.count(),
        }},
    )
    return len(changed) + len(metadata_only)


def query_demo(
    query: str,
    db_path: str = SETTINGS.db_path,
    min_similarity: float = SETTINGS.threshold_default,
    n_results: int = SETTINGS.n_results,
    model=None,
    collection=None,
) -> list[dict]:
    """Sanity-check the index with the same ranking code as POST /search."""
    if model is None:
        from sentence_transformers import SentenceTransformer

        device = resolve_device(SETTINGS.embed_device)
        log.info(
            "embedding device",
            extra={"extra_data": {
                "requested": SETTINGS.embed_device,
                "device": device,
            }},
        )
        model = SentenceTransformer(SETTINGS.model_name, device=device)

    if collection is None:
        client = chromadb.PersistentClient(path=db_path)
        collection = client.get_collection(SETTINGS.collection_name)

    raw = collection.query(
        query_embeddings=[model.encode(query).tolist()],
        n_results=n_results,
        include=["metadatas", "distances"],
    )
    metadatas = raw["metadatas"][0] if raw["metadatas"] else []
    distances = raw["distances"][0] if raw["distances"] else []
    return [
        result.model_dump()
        for result in rank_results(metadatas, distances, min_similarity)
    ]


# ---- CLI -------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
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
        default=SETTINGS.ingest_target,
        help="number of valid records to collect",
    )
    parser.add_argument(
        "--progress-every",
        type=int,
        default=SETTINGS.progress_every,
        help="log a harvest progress line every N valid records",
    )
    parser.add_argument(
        "--embed-chunk-size",
        type=int,
        default=SETTINGS.embed_chunk_size,
        help="embed and log in chunks of this many documents",
    )
    parser.add_argument(
        "--endpoint", default=SETTINGS.oai_endpoint, help="OAI-PMH endpoint URL"
    )
    parser.add_argument(
        "--json",
        default=SETTINGS.ingest_json_path,
        help="path of the harvested JSON file",
    )
    parser.add_argument(
        "--db", default=SETTINGS.db_path, help="path of the Chroma directory"
    )
    parser.add_argument(
        "--min-similarity",
        type=float,
        default=SETTINGS.threshold_default,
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
