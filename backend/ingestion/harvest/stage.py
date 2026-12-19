"""The harvest stage: fetch every OAI record and write `harvested.jsonl`.

Stage 1 writes every record the endpoint yields to `TEMP_DIR/harvested.jsonl` as
raw Dublin Core. Nothing is filtered, mapped, or dropped for its content: the
file is what the normalize stage reads, and a record that is useless to the
search corpus is still a record the later stages must see and count.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Iterable

from ..journal import _load_harvest_state, _read_harvested
from ..reporting import ProgressReporter
from ..support import durable, settings
from ..support.paths import harvest_paths, pipeline_paths
from . import client, page_state, xml
from .records import STATE_SCHEMA, _dc_sha256, _dublin_core, _harvested_lines, _harvested_record

log = logging.getLogger("aisen.ingest")


def harvest(
    target: int | None = None,
    endpoint: str | None = None,
    records: Iterable | None = None,
    progress_interval_seconds: int | None = None,
    fresh: bool = False,
    temp_dir: str | Path | None = None,
    stats: dict | None = None,
) -> list[dict]:
    """Fetch every record the endpoint yields and write `harvested.jsonl`.

    The run is resumable. Every page is written to `TEMP_DIR/harvested.jsonl`
    through `_atomic_write` and fsynced, then the cursor of the page just read
    is stored in `TEMP_DIR/harvest_state.json`; an interrupted harvest therefore
    loses at most the page in flight and the next run continues from that cursor
    instead of re-fetching the corpus.

    No record is filtered: live and deleted records alike are written verbatim,
    and the only drop reasons are `parse_error` (a record the parser could not
    read) and `duplicate` (the same identifier yielded twice inside one run —
    not a version decision, which is stage 3's job). `scanned == written +
    dropped_total` always holds, and `stats`, when given, is filled with those
    counters.

    `records` is injectable for tests. An injected iterable has no OAI response
    behind it, so there is no cursor, no page hash and no page boundary:
    everything is flushed once at the end.
    """
    s = settings.get()
    target = target if target is not None else s.ingest_target
    endpoint = endpoint if endpoint is not None else s.oai_endpoint

    if target < 1:
        raise ValueError(f"--target must be >= 1 (got {target})")

    progress_interval_s = max(0.1, float(progress_interval_seconds or s.progress_interval_seconds))
    paths = harvest_paths(temp_dir)
    state_path = paths["state"]
    journal_path = paths["journal"]
    harvested_path = pipeline_paths(temp_dir).harvested

    state: dict | None = None
    if fresh:
        discarded, _ = (
            _read_harvested(harvested_path)
            if harvested_path.exists() else ([], {})
        )
        # `journal` and `harvested` now name the same file (both
        # `harvested.jsonl`), so collect them into a set: `--fresh` unlinks each
        # path once instead of deleting the artifact twice.
        for path in {harvested_path, state_path, journal_path}:
            path.unlink(missing_ok=True)
        if discarded:
            log.info(
                "harvest artifact discarded",
                extra={"event": "harvest_artifact_discarded", "extra_data": {
                    "stage": "harvest_reset",
                    "scanned": len(discarded),
                    "kept": 0,
                    "dropped": {"fresh_reset": len(discarded)},
                    "dropped_total": len(discarded),
                }},
            )
        existing_records: list[dict] = []
        read_summary: dict = {}
    else:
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
                    f"harvest state {state_path} predates the harvested-v1 schema: "
                    "its counters describe a filtered corpus this stage no longer "
                    "writes, so it cannot be resumed. Re-run with --fresh harvest: "
                    "that discards the journal, the state, and the corpus rebuilt "
                    "from the new harvest alone."
                )
        existing_records, read_summary = _read_harvested(harvested_path)

    items: list[dict] = list(existing_records)
    # Content, not identity, decides whether a re-fetched record is a duplicate.
    # `on_disk` holds, per identifier, the position of the newest line already
    # in `harvested.jsonl` — the copy a re-fetched record supersedes — and
    # `seen` the identifiers this run has written, which stay one record per
    # run. Every line carries the `dc_sha256` of what it captured.
    on_disk: dict[str, int] = {}
    for position, record in enumerate(items):
        disk_identifier = str(record.get("oai_identifier") or "")
        if not disk_identifier:
            continue
        known = on_disk.get(disk_identifier)
        if known is None or int(record.get("receipt_index") or -1) >= int(
            items[known].get("receipt_index") or -1
        ):
            on_disk[disk_identifier] = position
    seen: set[str] = set()
    next_index = 0 if fresh else int(read_summary.get("max_receipt_index", -1)) + 1
    # `dropped` is this run's accounting carried across resumes; the reader's
    # own malformed-line counts are derived from the file every run, so they are
    # merged for reporting but never stored back into the state.
    dropped: dict[str, int] = dict(state.get("dropped") or {}) if state else {}
    read_dropped = dict(read_summary.get("dropped") or {})
    reported_dropped = page_state._merge_dropped(dropped, read_dropped)
    scanned = len(items) + sum(reported_dropped.values())
    resumed_at = len(items)
    skipped = int(dropped.get("parse_error") or 0)
    token = state.get("next_token") if state else None

    progress = ProgressReporter(
        "harvest", total=None, interval_s=progress_interval_s,
        start_done=scanned, message="harvest progress",
    )

    def progress_snapshot() -> tuple[int, dict[str, object]]:
        return scanned, {
            "kept": len(items),
            "dropped": page_state._merge_dropped(dropped, read_dropped),
            "dropped_total": sum(page_state._merge_dropped(dropped, read_dropped).values()),
        }

    def report_progress() -> None:
        done, extra = progress_snapshot()
        progress.report(done, extra=extra)

    def finish(**extra_counts: object) -> list[dict]:
        merged_dropped = page_state._merge_dropped(dropped, read_dropped)
        log.info(
            "harvest complete",
            extra={"event": "harvest_completed", "extra_data": {
                "valid": len(items),
                "scanned": scanned,
                "kept": len(items),
                "dropped": merged_dropped,
                "dropped_total": sum(merged_dropped.values()),
                "skipped": skipped,
                "resumed_from": resumed_at,
                "out": harvested_path,
                **extra_counts,
            }},
        )
        if stats is not None:
            stats.update({
                "scanned": scanned, "kept": len(items),
                "dropped": merged_dropped.copy(),
                "dropped_total": sum(merged_dropped.values()),
                "skipped": skipped,
            })
        return items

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

    if resumed_at >= target:
        # The artifact already holds at least the requested records, so a top-up
        # request would fetch one extra record for nothing.
        return finish()

    harvested_path.parent.mkdir(parents=True, exist_ok=True)
    if records is not None:
        stream = records
    else:
        # Sickle 0.7.0 performs the first HTTP request inside ListRecords(),
        # before the returned iterator can be wrapped by progress.iterate().
        with progress.heartbeat(progress_snapshot):
            stream = client._default_records(endpoint, token)

    from sickle.oaiexceptions import NoRecordsMatch

    # The harvester walks one page at a time so a page can be committed before
    # the next request. With an injected iterable there is no page boundary to
    # commit at, which is why `records` is only used by tests.
    page: list[dict] = []

    def commit_page(scanned_so_far: int, cursor: str | None) -> None:
        """Write the artifact, fsync it, then move the cursor to `cursor`.

        Artifact first: a crash between the two writes leaves the file ahead of
        the checkpoint, and the replayed page is deduplicated by identifier.
        The opposite order would skip records permanently. `cursor` is captured
        while the page that produced the buffered records was still the current
        response, so it can never name a later page.
        """
        if not page:
            return
        durable._atomic_write(harvested_path, _harvested_lines(items))
        page.clear()
        durable._atomic_write(
            state_path,
            json.dumps(
                page_state._state_payload(
                    state,
                    next_token=cursor,
                    written=len(items),
                    scanned=scanned_so_far,
                    dropped=dropped,
                    target=target,
                    endpoint=endpoint,
                ),
                indent=2,
            )
            + "\n",
        )

    iterator = progress.iterate(stream, progress_snapshot)
    current_cursor: str | None = None
    page_remaining: int | None = None

    def page_consumed() -> None:
        """Count one record off the current page and commit when it is drained.

        Every record the response contains counts, including the ones skipped
        as parse errors or duplicates: the cursor may only advance once the
        whole page has been accounted for, or a resume would skip the rest.
        """
        nonlocal page_remaining
        if page_remaining is None:
            return
        page_remaining -= 1
        if page_remaining <= 0:
            commit_page(scanned, current_cursor)
            page_remaining = None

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

            records_in_page = xml._page_record_count(stream)
            if records_in_page is not None:
                cursor = xml._page_cursor(stream)
                if page_remaining is not None and cursor != current_cursor:
                    # The iterator fetched the next response before yielding
                    # this record, so the buffer belongs to the page named by
                    # the previous cursor.
                    commit_page(scanned, current_cursor)
                current_cursor = cursor
                page_remaining = records_in_page

            scanned += 1
            header = getattr(record, "header", None)
            identifier = str(getattr(header, "identifier", "") or "").strip()
            datestamp = str(getattr(header, "datestamp", "") or "")
            sets = [str(value) for value in (getattr(header, "setSpecs", None) or [])]
            deleted = bool(getattr(record, "deleted", False))

            # One bad record must not throw away a stage that has already read
            # 40,000 good ones. The cursor is page-granular, so the warning
            # carries the identifier: it will not be fetched again.
            try:
                if deleted:
                    dc: dict = {}
                else:
                    metadata = record.metadata
                    if not isinstance(metadata, dict):
                        raise TypeError(
                            f"metadata is {type(metadata).__name__}, not a mapping"
                        )
                    dc = _dublin_core(metadata)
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
                page_consumed()
                continue

            # Content, not identity, decides duplication. An identical payload
            # is the same fetch seen twice — a crash replay re-lists a page
            # whose records already reached disk — so it is dropped. A changed
            # payload is a new version: it is kept with a new `receipt_index`,
            # which outranks the copy it supersedes so stage 3 resolves it.
            # On resume the copy on disk is the one the fetch supersedes;
            # within one run an identifier is collapsed however often it
            # repeats, as it always has, because only a cross-run fetch can be
            # the new version.
            fingerprint = _dc_sha256(dc, deleted)
            on_disk_index = on_disk.get(identifier) if identifier else None
            if identifier and (
                identifier in seen
                or (
                    on_disk_index is not None
                    and str(items[on_disk_index].get("dc_sha256") or "")
                    == fingerprint
                )
            ):
                dropped["duplicate"] = dropped.get("duplicate", 0) + 1
                report_progress()
                page_consumed()
                continue
            if identifier:
                seen.add(identifier)
                on_disk[identifier] = len(items)

            items.append(_harvested_record(
                oai_identifier=identifier,
                oai_datestamp=datestamp,
                deleted=deleted,
                sets=sets,
                receipt_index=next_index,
                page_sha256=xml._page_sha256(stream),
                dc=dc,
            ))
            next_index += 1
            page.append(items[-1])
            report_progress()
            page_consumed()
            if len(items) >= target:
                break
    finally:
        try:
            commit_page(scanned, current_cursor)
        finally:
            iterator.close()

    # `commit_page` already persisted the artifact and the cursor for the last
    # page (either at the drain or in the `finally` above), so there is nothing
    # left to write here. A second write would repeat the same page's cursor and
    # double-count the boundary.
    return finish()
