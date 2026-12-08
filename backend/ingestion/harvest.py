"""OAI-PMH record parsing and the resumable full harvest (pipeline stage 1).

Stage 1 writes every record the endpoint yields to `TEMP_DIR/harvested.jsonl` as
raw Dublin Core. Nothing is filtered, mapped, or dropped for its content: the
file is what the normalize stage reads, and a record that is useless to the
search corpus is still a record the later stages must see and count.

`OAIRecordError` lives here rather than in the sync module because it is raised
while parsing a record; the sync stage imports it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from pathlib import Path
from typing import Iterable

import requests

from . import settings
from .journal import _load_harvest_state, _read_harvested, _write
from .paths import harvest_paths, pipeline_paths
from .reporting import ProgressReporter, _utc_now

log = logging.getLogger("aisen.ingest")

# The state file must say which pipeline wrote it. A state from the old
# filtered-corpus harvest counts kept records and cannot be reconciled with a
# raw artifact, so it is refused instead of guessed at (plan §7).
STATE_SCHEMA = "harvested-v1"

# The repository has no date for this record. Data, not a message, and shown to
# users, so it stays Indonesian. Retained for `index.py`, which still reads it.
UNKNOWN_DATE = "Tanggal tidak diketahui"

# The fifteen Dublin Core elements `oai_dc` may carry, in schema order. Every
# record's `dc` object has exactly these keys; an absent element is `[]`.
DC_FIELDS = (
    "title", "creator", "subject", "description", "publisher", "contributor",
    "date", "type", "format", "identifier", "source", "language", "relation",
    "coverage", "rights",
)

# XML 1.0 permits #x9, #xA, #xD, [#x20-#xD7FF], [#xE000-#xFFFD] and
# [#x10000-#x10FFFF]; everything else must go before a parser sees it.
# eprints2 emits U+FFFE inside at least one abstract, which is what expat
# rejects, and the cursor is page-granular, so an unrepaired page wedges the
# harvest permanently.
_ILLEGAL_XML_CHARS = re.compile(
    "[^\u0009\u000A\u000D\u0020-\uD7FF\uE000-\uFFFD\U00010000-\U0010FFFF]"
)

# A page fetch is the only step retried, and only for a transient network
# failure. The page is the unit of resume, so one stalled read must not discard
# the records already committed; but an OAI `<error>` is the endpoint answering,
# not a stall, and retrying it would only add delay to a correct response.
HARVEST_PAGE_ATTEMPTS = 3
HARVEST_PAGE_RETRY_INITIAL_S = 1.0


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


def _strip_illegal_xml_chars(raw: bytes) -> tuple[bytes, list[int]]:
    """Drop characters XML 1.0 forbids; return the bytes and the code points removed.

    Ported from the raw dump tool (`_repair`), which is the measured reference:
    it decoded as UTF-8 and re-encoded the same way, and every repaired page it
    recorded parsed afterwards.
    """
    removed: list[int] = []

    def _drop(match) -> str:
        removed.append(ord(match.group(0)))
        return ""

    text = raw.decode("utf-8", "replace")
    return _ILLEGAL_XML_CHARS.sub(_drop, text).encode("utf-8"), removed


def _dc_sha256(dc: dict, deleted: bool) -> str:
    """Hash the verbatim `dc` payload and the tombstone flag (plan §3).

    This is the hidden-edit detector: it is computable from a raw
    `harvested.jsonl` line alone, so a full sync can compare two snapshots
    without the embedded document or refined metadata.
    """
    payload = json.dumps(
        {"dc": dc, "deleted": deleted},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _dublin_core(metadata: dict) -> dict:
    """The verbatim `oai_dc` mapping: every element a list, absent ones empty."""
    return {field: _as_list(metadata.get(field)) for field in DC_FIELDS}


def _harvested_record(
    *,
    oai_identifier: str,
    oai_datestamp: str,
    deleted: bool,
    sets: list[str],
    receipt_index: int,
    page_sha256: str,
    dc: dict,
) -> dict:
    """One `harvested.jsonl` line (plan §3). No derived fields, no mapping."""
    return {
        "oai_identifier": oai_identifier,
        "oai_datestamp": oai_datestamp,
        "deleted": deleted,
        "sets": sets,
        "receipt_index": receipt_index,
        "page_sha256": page_sha256,
        "dc_sha256": _dc_sha256(dc, deleted),
        "dc": dc,
    }


def _harvested_lines(records: Iterable[dict]) -> str:
    """Serialize records as JSONL. One object per line, in the order given."""
    return "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)


class _RepairingClient:
    """Wrap an OAI client so a page is repaired before XML 1.0 parsing rejects it.

    sickle parses the response body in `OAIResponse.xml`, reading
    `http_response.content` eagerly. Rewriting that body before the property is
    first touched is the only place the bytes can be fixed; the original bytes
    are kept for `page_sha256`, so the hash still names the page as the endpoint
    served it, not the repaired copy.
    """

    def __init__(self, client) -> None:
        self._client = client
        self.page_number = 0
        self.last_page_sha256 = ""

    def __getattr__(self, name):
        return getattr(self._client, name)

    def _harvest_page(self, params):
        """Fetch one page, retrying a transient network failure.

        Only `self._client.harvest` is retried: never the record loop, never the
        repair, never a write. `NoRecordsMatch` and every other OAI `<error>`
        pass through untouched — those are answers, not stalls.
        """
        token = params.get("resumptionToken") or "-"
        attempt = 0
        delay = HARVEST_PAGE_RETRY_INITIAL_S
        while True:
            attempt += 1
            try:
                return self._client.harvest(**params)
            except (requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout) as error:
                # `ReadTimeout` and `ConnectTimeout` are both `Timeout`.
                retryable, failure = True, error
            except requests.exceptions.HTTPError as error:
                status = getattr(error.response, "status_code", None)
                retryable, failure = status is not None and 500 <= status < 600, error
            if not retryable:
                raise failure
            if attempt >= HARVEST_PAGE_ATTEMPTS:
                raise RuntimeError(
                    f"harvest page {self.page_number + 1} failed after "
                    f"{attempt} attempts: {type(failure).__name__}: {failure}"
                ) from failure
            log.warning(
                "harvest page fetch failed; retrying",
                extra={"event": "harvest_page_retry", "extra_data": {
                    "stage": "harvest",
                    "page": self.page_number + 1,
                    "attempt": attempt,
                    "max_attempts": HARVEST_PAGE_ATTEMPTS,
                    "error_type": type(failure).__name__,
                    "token": token,
                    "delay_s": delay,
                }},
            )
            time.sleep(delay)
            delay *= 2

    def harvest(self, **params):
        response = self._harvest_page(params)
        if params.get("verb") != "ListRecords":
            return response
        self.page_number += 1
        raw = response.http_response.content
        self.last_page_sha256 = hashlib.sha256(raw).hexdigest()
        repaired, removed = _strip_illegal_xml_chars(raw)
        if removed:
            log.warning(
                "harvest repaired an illegal XML page",
                extra={"event": "harvest_page_repaired", "extra_data": {
                    "stage": "harvest",
                    "page": self.page_number,
                    "token": params.get("resumptionToken") or "-",
                    "removed": ["U+%04X" % code for code in removed],
                    "removed_count": len(removed),
                    "bytes": len(raw),
                }},
            )
            response.http_response._content = repaired
        return response

    def ListRecords(self, ignore_deleted: bool = False, **params):
        """`Sickle.ListRecords`, but with this wrapper as the iterator's client.

        The iterator is the thing that calls `harvest()` for every page, so it
        must be handed the wrapper; building the iterator through the wrapped
        client would leave the first page (fetched inside the iterator's
        constructor) unrepaired.
        """
        params = dict(params)
        params.update({"verb": "ListRecords"})
        return self._client.iterator(self, params, ignore_deleted=ignore_deleted)


def _default_records(endpoint: str, token: str | None = None) -> Iterable:
    """OAI-PMH record stream, optionally resumed from a `resumptionToken`."""
    from sickle import Sickle  # lazy: only harvesting needs this dependency

    params = {"metadataPrefix": "oai_dc"}
    if token:
        params["resumptionToken"] = token
    # `ignore_deleted=False` (sickle's default) is what the first full harvest
    # used. Stage 1 writes deleted records as tombstones instead of dropping
    # them, so switching it would change the artifact's contents and is never
    # inferred at resume time — a resumed run must see the same stream the
    # first one did.
    client = Sickle(endpoint, timeout=settings.get().oai_request_timeout_seconds)
    if hasattr(client, "harvest") and hasattr(client, "iterator"):
        # The wrapper needs the real client's `harvest` (to repair the body)
        # and `iterator` (to build the page iterator around itself). A fake
        # client substituted by a test has neither, so it is used as-is.
        client = _RepairingClient(client)
    return client.ListRecords(**params)


def _resume_snapshot() -> dict | None:
    """What a run is about to inherit, or None if it starts from scratch.

    Read before the harvest stage runs, so the history entry says "resumed at
    200" instead of leaving the reader to infer it from a target of 500. Only
    the readable numbers are recorded: the cursor itself is an opaque, URL-
    encoded resume detail and would be noise in a history file.
    """
    paths = harvest_paths()
    try:
        handle = pipeline_paths().harvested.open("r", encoding="utf-8")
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


def _page_sha256(stream) -> str:
    """sha256 of the raw bytes of the page the stream is currently yielding.

    Empty for an injected iterable or the seed import, neither of which has an
    HTTP response behind the record (plan §3, §7).
    """
    client = getattr(stream, "sickle", None)
    return str(getattr(client, "last_page_sha256", "") or "")


def _state_payload(
    existing: dict | None,
    *,
    next_token: str | None,
    written: int,
    scanned: int,
    dropped: dict[str, int],
    target: int,
    endpoint: str,
) -> dict:
    """Merge the resume fields into whatever the state already holds.

    `from` and `from_granularity` belong to the sync stage; a harvest run must
    not clear them, or the next `--sync` would lose its window.
    """
    payload = dict(existing or {})
    payload.update({
        "schema": STATE_SCHEMA,
        "next_token": next_token,
        "written": written,
        "scanned": scanned,
        "dropped": dict(dropped),
        "target": target,
        "endpoint": endpoint,
        "updated_at": _utc_now(),
    })
    return payload


def _merge_dropped(*counts: dict[str, int]) -> dict[str, int]:
    merged: dict[str, int] = {}
    for count in counts:
        for reason, value in count.items():
            merged[reason] = merged.get(reason, 0) + int(value)
    return merged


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
    # run. Every line carries the `dc_sha256` of what it captured (§5a).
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
    reported_dropped = _merge_dropped(dropped, read_dropped)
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
            "dropped": _merge_dropped(dropped, read_dropped),
            "dropped_total": sum(_merge_dropped(dropped, read_dropped).values()),
        }

    def report_progress() -> None:
        done, extra = progress_snapshot()
        progress.report(done, extra=extra)

    def finish(**extra_counts: object) -> list[dict]:
        merged_dropped = _merge_dropped(dropped, read_dropped)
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
            stream = _default_records(endpoint, token)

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
        _write(harvested_path, _harvested_lines(items))
        page.clear()
        _write(
            state_path,
            json.dumps(
                _state_payload(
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

            records_in_page = _page_record_count(stream)
            if records_in_page is not None:
                cursor = _page_cursor(stream)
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
            # which outranks the copy it supersedes so stage 3 resolves it
            # (§5a). On resume the copy on disk is the one the fetch supersedes;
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
                page_sha256=_page_sha256(stream),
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
