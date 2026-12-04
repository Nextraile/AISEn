"""OAI-PMH record parsing and the full (resumable) harvest.

Split out of `ingest.py`. `OAIRecordError` lives here rather than in the sync
module because it is raised while parsing a record; the sync stage imports it.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Iterable

from . import settings
from .journal import _load_harvest_state, _read_journal, _write
from .paths import harvest_paths, sync_pending_path
from .reporting import ProgressReporter, _utc_now

log = logging.getLogger("aisen.ingest")

# The repository has no date for this record. Data, not a message, and shown to
# users, so it stays Indonesian.
UNKNOWN_DATE = "Tanggal tidak diketahui"

# `sickle` forwards extra constructor kwargs to `requests`, so this bounds each
# socket operation (connect and read), not the whole page transfer.
OAI_REQUEST_TIMEOUT_SECONDS = 60

class OAIRecordError(ValueError):
    """A malformed OAI record blocks sync checkpoint advancement.

    Counts are attached so a failed sync can account for the record without
    committing the sync checkpoint.
    """

    def __init__(
        self, message: str, *, records_seen: int = 1,
        dropped: dict[str, int] | None = None, identifier: str | None = None,
        reason: str = "blocked",
    ) -> None:
        super().__init__(message)
        self.records_seen = int(records_seen)
        self.dropped = dict(dropped or {reason: 1})
        self.records_kept = max(0, self.records_seen - sum(self.dropped.values()))
        self.identifier = identifier
        self.reason = reason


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
        and len(description.strip()) > settings.get().min_description_chars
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
    return Sickle(endpoint, timeout=OAI_REQUEST_TIMEOUT_SECONDS).ListRecords(**params)


def _journal_unreadable(path: Path) -> bool:
    """True when the journal is there but cannot be opened for reading."""
    if not path.exists():
        return False
    try:
        with path.open("r", encoding="utf-8"):
            pass
    except OSError:
        return True
    return False


def _resume_snapshot() -> dict | None:
    """What a run is about to inherit, or None if it starts from scratch.

    Read before the harvest stage runs, so the history entry says "resumed at
    200" instead of leaving the reader to infer it from a target of 500. Only
    the readable numbers are recorded: the cursor itself is an opaque, URL-
    encoded resume detail and would be noise in a history file.
    """
    paths = harvest_paths()
    try:
        handle = paths["journal"].open("r", encoding="utf-8")
    except OSError:
        return None
    records = 0
    bytes_read = 0
    progress = ProgressReporter(
        "harvest_resume", total=None,
        message="harvest resume snapshot progress",
    )
    def resume_snapshot() -> tuple[int, dict[str, object]]:
        return records, {"bytes_read": bytes_read, "records_read": records}

    with handle:
        for line in progress.iterate(handle, resume_snapshot):
            bytes_read += len(line.encode("utf-8"))
            if line.strip():
                records += 1
                progress.report(
                    records, extra={"bytes_read": bytes_read, "records_read": records}
                )
    if not records:
        return None
    state = _load_harvest_state(paths["state"]) or {}
    return {"records": records, "scanned": state.get("scanned")}


_OAI_NS = "{http://www.openarchives.org/OAI/2.0/}"


def _rebuild_journal_from_corpus(out: Path, journal: Path) -> tuple[int, int, bool]:
    """Replace the journal with the corpus `documents.json` already holds.

    Every corpus row is classified as kept or dropped before the journal is
    replaced. If the corpus is unreadable, every previously readable journal
    record is also attributed to `corpus_unreadable` rather than disappearing.
    Returns `(records_written, records_dropped_from_old_journal, readable)`.
    """
    try:
        items = json.loads(out.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        items = None
    if not isinstance(items, list):
        items = None
    readable = items is not None
    if items is None:
        items = []

    known: list[dict] = []
    seen: set[str] = set()
    dropped: dict[str, int] = {}
    filter_progress = ProgressReporter(
        "harvest", total=len(items), message="harvest journal filter progress"
    )
    filter_done = 0

    def filter_snapshot() -> tuple[int, dict[str, object]]:
        return filter_done, {
            "kept": len(known),
            "dropped": dropped.copy(),
            "dropped_total": sum(dropped.values()),
        }

    for position, item in filter_progress.iterate(
        enumerate(items, start=1), filter_snapshot
    ):
        if not isinstance(item, dict):
            dropped["invalid_entry"] = dropped.get("invalid_entry", 0) + 1
        else:
            identifier = str(item.get("oai_identifier") or "").strip()
            if not identifier:
                dropped["missing_identifier"] = dropped.get("missing_identifier", 0) + 1
            elif identifier in seen:
                dropped["duplicate"] = dropped.get("duplicate", 0) + 1
            else:
                seen.add(identifier)
                known.append(item)
        filter_done = position
        filter_progress.report(
            position,
            extra={
                "kept": len(known),
                "dropped": dropped.copy(),
                "dropped_total": sum(dropped.values()),
            },
        )

    lines = []
    write_progress = ProgressReporter(
        "harvest", total=len(known), message="harvest journal rebuild progress"
    )
    write_done = 0

    def write_snapshot() -> tuple[int, dict[str, object]]:
        return write_done, {"kept": write_done, "records_written": write_done}

    for position, item in write_progress.iterate(
        enumerate(known, start=1), write_snapshot
    ):
        payload = dict(item)
        payload["_identifier"] = str(item["oai_identifier"]).strip()
        lines.append(json.dumps(payload, ensure_ascii=False))
        write_done = position
        write_progress.report(
            position, extra={"kept": position, "records_written": position}
        )

    previous_journal_stats: dict = {}
    existing, _ = _read_journal(journal, stats=previous_journal_stats)
    records_dropped_from_old_journal = len(existing)
    _write(journal, "".join(line + chr(10) for line in lines))

    if readable:
        # The old journal is also a scanned input to this replacement. Count
        # entries that no longer exist in the current corpus (withdrawn or
        # otherwise excluded) instead of treating them as silently overwritten.
        current_identifiers: set[str] = set()
        current_id_progress = ProgressReporter(
            "harvest", total=len(known),
            message="harvest journal current identifier progress",
        )
        current_id_done = 0

        def current_id_snapshot() -> tuple[int, dict[str, object]]:
            return current_id_done, {"identifiers_indexed": current_id_done}

        for position, item in current_id_progress.iterate(
            enumerate(known, start=1), current_id_snapshot
        ):
            current_identifiers.add(
                str(item.get("oai_identifier") or "").strip()
            )
            current_id_done = position
            current_id_progress.report(
                position, extra={"identifiers_indexed": position}
            )
        old_journal_dropped = dict(previous_journal_stats.get("dropped") or {})
        old_journal_kept = 0
        old_compare_progress = ProgressReporter(
            "harvest", total=len(existing),
            message="harvest journal replacement comparison progress",
        )
        old_compare_done = 0

        def old_compare_snapshot() -> tuple[int, dict[str, object]]:
            return old_compare_done, {
                "kept": old_journal_kept,
                "dropped": old_journal_dropped.copy(),
                "dropped_total": sum(old_journal_dropped.values()),
            }

        for old_position, old_item in old_compare_progress.iterate(
            enumerate(existing, start=1), old_compare_snapshot
        ):
            identifier = str(old_item.get("oai_identifier") or "").strip()
            if not identifier:
                old_journal_dropped["missing_identifier"] = (
                    old_journal_dropped.get("missing_identifier", 0) + 1
                )
            elif identifier in current_identifiers:
                old_journal_kept += 1
            else:
                old_journal_dropped["absent_from_corpus"] = (
                    old_journal_dropped.get("absent_from_corpus", 0) + 1
                )
            old_compare_done = old_position
            old_compare_progress.report(
                old_compare_done,
                extra={
                    "kept": old_journal_kept,
                    "dropped": old_journal_dropped.copy(),
                    "dropped_total": sum(old_journal_dropped.values()),
                },
            )
        log.info(
            "harvest journal replacement complete",
            extra={"event": "harvest_journal_replacement_completed", "extra_data": {
                "stage": "harvest_journal_replacement",
                "scanned": int(previous_journal_stats.get("scanned") or 0),
                "kept": old_journal_kept,
                "dropped": old_journal_dropped,
                "dropped_total": sum(old_journal_dropped.values()),
            }},
        )
        log.info(
            "harvest journal rebuild complete",
            extra={"event": "harvest_journal_rebuild_completed", "extra_data": {
                "stage": "harvest_journal_rebuild",
                "scanned": len(items),
                "kept": len(known),
                "dropped": dropped,
                "dropped_total": sum(dropped.values()),
                "source_readable": True,
            }},
        )
    else:
        # The corpus could not be read, so all valid rows from the old journal
        # are discarded too. Combine them with any malformed/duplicate journal
        # lines so the discarded journal's counts still reconcile exactly.
        discarded = dict(previous_journal_stats.get("dropped") or {})
        if existing:
            discarded["corpus_unreadable"] = len(existing)
        log.warning(
            "harvest journal discarded, corpus unreadable",
            extra={"event": "harvest_journal_discarded_unreadable", "extra_data": {
                "stage": "harvest_journal_rebuild",
                "reason": "oai_sync_pending.json",
                "scanned": int(previous_journal_stats.get("scanned") or 0),
                "kept": 0,
                "dropped": discarded,
                "dropped_total": sum(discarded.values()),
                "source_readable": False,
            }},
        )

    return len(known), records_dropped_from_old_journal if not readable else 0, readable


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


def harvest(
    target: int | None = None,
    endpoint: str | None = None,
    output: str | Path | None = None,
    records: Iterable | None = None,
    progress_interval_seconds: int | None = None,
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
    s = settings.get()
    target = target if target is not None else s.ingest_target
    endpoint = endpoint if endpoint is not None else s.oai_endpoint
    output = output if output is not None else s.ingest_json_path

    if target < 1:
        raise ValueError(f"--target must be >= 1 (got {target})")

    progress_interval_s = max(0.1, float(progress_interval_seconds or s.progress_interval_seconds))
    paths = harvest_paths(temp_dir)
    journal, state_path, out = paths["journal"], paths["state"], Path(output)

    if fresh:
        discarded, _ = _read_journal(journal) if journal.exists() else ([], set())
        for path in (journal, state_path):
            path.unlink(missing_ok=True)
        if discarded:
            log.info(
                "harvest journal discarded",
                extra={"event": "harvest_journal_discarded_reset", "extra_data": {
                    "stage": "harvest_journal_reset",
                    "scanned": len(discarded),
                    "kept": 0,
                    "dropped": {"fresh_reset": len(discarded)},
                    "dropped_total": len(discarded),
                }},
            )

    if _journal_unreadable(journal):
        raise ValueError(
            f"harvest journal {journal} exists but cannot be read; refusing to resume "
            "from a cursor whose records are unreadable. Fix its permissions, or re-run "
            "with --fresh: that deletes harvest.jsonl and harvest_state.json and rebuilds "
            "documents.json from the new harvest alone, capped at --target "
            f"({target}); without a larger --target the result is a smaller corpus than "
            "the one on disk."
        )

    # A sync that died between its journal rewrite and its documents.json write
    # leaves the journal post-sync and the corpus pre-sync. Resuming from that
    # journal would restore records the sync had just withdrawn, so the journal
    # is rebuilt from the corpus instead. The cursor is kept: the corpus and the
    # journal disagree only past the window sync already scanned, so re-fetching
    # from the top would be wasted work.
    if not fresh and sync_pending_path(temp_dir).exists():
        _rebuild_journal_from_corpus(out, journal)

    items, seen = _read_journal(journal)
    state = _load_harvest_state(state_path) or {}
    token = state.get("next_token") or None
    scanned = int(state.get("scanned") or 0)
    resumed_at = len(items)
    # The journal is fsynced before the page cursor/state is advanced. If the
    # process died in that small window, some kept records are already in the
    # journal but are not included in the checkpoint's scanned/valid totals.
    # Count those persisted records as kept work before the page is replayed;
    # replayed copies will then be counted as duplicates, preserving
    # scanned == kept + dropped across recovery.
    checkpoint_valid = int(state.get("valid") or 0)
    journal_ahead = max(0, resumed_at - checkpoint_valid)
    scanned += journal_ahead
    dropped: dict[str, int] = {
        str(reason): int(count)
        for reason, count in (state.get("dropped") or {}).items()
    }
    # Checkpoint counters are the authority for how many records should have
    # been dropped before the journal-ahead window. Preserve reason detail only
    # when it reconciles; otherwise report the difference as unclassified.
    expected_dropped = max(0, scanned - resumed_at)
    recorded_dropped = sum(dropped.values())
    if recorded_dropped != expected_dropped:
        if dropped:
            log.warning(
                "harvest resume drop accounting reconciled",
                extra={"event": "harvest_resume_accounting_reconciled", "extra_data": {
                    "expected_dropped": expected_dropped,
                    "recorded_dropped": recorded_dropped,
                }},
            )
        dropped = (
            {"previously_unclassified": expected_dropped}
            if expected_dropped else {}
        )
    skipped = int(dropped.get("parse_error") or 0)
    progress = ProgressReporter(
        "harvest", total=None, interval_s=progress_interval_s,
        start_done=scanned, message="harvest progress",
    )

    def progress_snapshot() -> tuple[int, dict[str, object]]:
        return scanned, {
            "kept": len(items),
            "dropped": dropped.copy(),
            "dropped_total": sum(dropped.values()),
        }

    def report_progress() -> None:
        done, extra = progress_snapshot()
        progress.report(done, extra=extra)

    if resumed_at:
        log.info(
            "harvest resume",
            extra={"event": "resume", "extra_data": {
                "stage": "harvest", "done": resumed_at, "total": target,
                "percent": min(100.0, 100.0 * resumed_at / target) if target else None,
                "rate_per_s": None, "eta_s": None, "reused": resumed_at,
                "token": token or "-",
            }},
        )

    if len(items) >= target:
        # The journal may predate OAI identity fields in documents.json. Always
        # refresh the output from the journal, even when the target is already met.
        _write(out, json.dumps(items, ensure_ascii=False, indent=2))
        log.info(
            "harvest complete",
            extra={"event": "harvest_completed", "extra_data": {
                "valid": len(items),
                "scanned": scanned,
                "kept": len(items),
                "dropped": dropped,
                "dropped_total": sum(dropped.values()),
                "skipped": skipped,
                "resumed_from": resumed_at,
                "out": out,
            }},
        )
        if stats is not None:
            stats.update({
                "scanned": scanned, "kept": len(items),
                "dropped": dropped.copy(), "dropped_total": sum(dropped.values()),
                "skipped": skipped,
            })
        return items

    journal.parent.mkdir(parents=True, exist_ok=True)
    if records is not None:
        stream = records
    else:
        # Sickle 0.7.0 performs the first HTTP request inside ListRecords(),
        # before the returned iterator can be wrapped by progress.iterate().
        with progress.heartbeat(progress_snapshot):
            stream = _default_records(endpoint, token)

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
        _write(out, json.dumps(items, ensure_ascii=False, indent=2))
        _write(
            state_path,
            json.dumps(
                {
                    "next_token": _page_cursor(stream),
                    "valid": len(items),
                    "scanned": scanned_so_far,
                    "dropped": dropped.copy(),
                    "target": target,
                    "endpoint": endpoint,
                    "updated_at": _utc_now(),
                },
                indent=2,
            )
            + "\n",
        )

    iterator = progress.iterate(stream, progress_snapshot)
    try:
        while True:
            try:
                record = next(iterator)
            except StopIteration:
                break
            except NoRecordsMatch:
                # The repository answers an exhausted offset with an <error>.
                log.info("harvest reached the end of the list", extra={"event": "harvest_end_of_list"})
                break

            scanned += 1
            header = getattr(record, "header", None)
            identifier = str(getattr(header, "identifier", "") or "")
            datestamp = str(getattr(header, "datestamp", "") or "")

            try:
                metadata = record.metadata
            except AttributeError:
                # a deleted record carries no metadata: not an error
                dropped["deleted"] = dropped.get("deleted", 0) + 1
                report_progress()
                continue
            except Exception as error:  # noqa: BLE001 - malformed record payload
                # A metadata accessor that raises counts as one parse-error
                # drop, so `scanned == kept + dropped_total` still holds; the
                # warning carries the identifier because the cursor is
                # page-granular and this record will not be fetched again.
                skipped += 1
                dropped["parse_error"] = dropped.get("parse_error", 0) + 1
                log.warning(
                    "harvest skipped record",
                    extra={"event": "harvest_record_metadata_parse_failed", "extra_data": {
                        "id": identifier or "-",
                        "reason": "metadata: {}: {}".format(type(error).__name__, error),
                    }},
                )
                report_progress()
                continue

            # Both the filter and the mapping read fields that a broken record
            # can leave malformed (a non-list <dc:creator>, a value that is not
            # a string), so both are guarded: one bad record must not abort a
            # 48k-record harvest. Skipping is safe because the cursor is
            # page-granular, so the record will not be fetched again; the
            # warning is the only trace, which is why it carries the identifier.
            try:
                if not is_valid_record(metadata):
                    dropped["unsuitable"] = dropped.get("unsuitable", 0) + 1
                    report_progress()
                    continue
                identifier = identifier.strip()
                item = record_to_item(
                    metadata,
                    oai_identifier=identifier,
                    oai_datestamp=datestamp,
                )
            except Exception as error:  # noqa: BLE001 - one bad record is not fatal
                skipped += 1
                dropped["parse_error"] = dropped.get("parse_error", 0) + 1
                log.warning(
                    "harvest skipped record",
                    extra={"event": "harvest_record_conversion_failed", "extra_data": {
                        "id": identifier or "-",
                        "reason": "{}: {}".format(type(error).__name__, error),
                    }},
                )
                report_progress()
                continue

            # The index uses the OAI identifier when present and the document
            # URL otherwise. Reject records without either identity here so
            # harvest counts only records that can actually be indexed.
            effective_identity = identifier or (
                "url:" + str(item.get("url") or "").strip()
                if str(item.get("url") or "").strip() else ""
            )
            if not effective_identity:
                dropped["missing_identity"] = dropped.get("missing_identity", 0) + 1
                report_progress()
                continue

            if effective_identity in seen:
                dropped["duplicate"] = dropped.get("duplicate", 0) + 1
                report_progress()
                continue

            seen.add(effective_identity)
            items.append(item)
            page.append((effective_identity, items[-1]))
            report_progress()
            if len(items) >= target:
                break
            # Commit when the response that produced the buffered records has
            # been fully consumed. `_page_record_count` is None for an injected
            # iterable, so tests fall through to the single flush in `finally`.
            records_in_page = _page_record_count(stream)
            if records_in_page is not None and len(page) >= records_in_page:
                commit_page(scanned)
    finally:
        try:
            commit_page(scanned)
        finally:
            iterator.close()

    _write(out, json.dumps(items, ensure_ascii=False, indent=2))

    log.info(
        "harvest complete",
        extra={"event": "harvest_completed", "extra_data": {
            "valid": len(items),
            "scanned": scanned,
            "kept": len(items),
            "dropped": dropped,
            "dropped_total": sum(dropped.values()),
            "skipped": skipped,
            "resumed_from": resumed_at,
            "out": out,
        }},
    )
    if stats is not None:
        stats.update({
            "scanned": scanned, "kept": len(items),
            "dropped": dropped.copy(), "dropped_total": sum(dropped.values()),
            "skipped": skipped,
        })
    return items
