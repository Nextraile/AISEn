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
from .reporting import _utc_now

log = logging.getLogger("aisen.ingest")

# The repository has no date for this record. Data, not a message, and shown to
# users, so it stays Indonesian.
UNKNOWN_DATE = "Tanggal tidak diketahui"

class OAIRecordError(ValueError):
    """An OAI-PMH record is malformed, so the sync checkpoint must not advance."""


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


_OAI_NS = "{http://www.openarchives.org/OAI/2.0/}"


def _rebuild_journal_from_corpus(out: Path, journal: Path) -> tuple[int, int, bool]:
    """Replace the journal with the corpus `documents.json` already holds.

    The corpus is the last committed state, so rebuilding from it drops any
    record a sync withdrew and restores any it updated. A missing or unreadable
    corpus is not a reason to stop: the harvest re-creates the output anyway,
    and silently keeping the stale journal would be the worse outcome.

    Returns `(records_written, records_dropped, corpus_was_readable)`. The
    counts let the caller say whether it acted and how much went away; the flag
    separates "rebuilt from a real corpus" from the destructive case, where the
    corpus could not be read and every record the journal held was thrown away
    for nothing. The outcome is identical either way, so only the log differs.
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
    known = [
        item for item in items
        if isinstance(item, dict) and str(item.get("oai_identifier") or "").strip()
    ]
    lines = []
    for item in known:
        payload = dict(item)
        payload["_identifier"] = str(item["oai_identifier"]).strip()
        lines.append(json.dumps(payload, ensure_ascii=False))
    existing, _ = _read_journal(journal)
    dropped = len(existing) if not readable else 0
    _write(journal, "".join(line + "\n" for line in lines))
    return len(known), dropped, readable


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
    s = settings.get()
    target = target if target is not None else s.ingest_target
    endpoint = endpoint if endpoint is not None else s.oai_endpoint
    output = output if output is not None else s.ingest_json_path

    if target < 1:
        raise ValueError(f"--target must be >= 1 (got {target})")

    every = progress_every or s.progress_every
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

    # A sync that died between its journal rewrite and its documents.json write
    # leaves the journal post-sync and the corpus pre-sync. Resuming from that
    # journal would restore records the sync had just withdrawn, so the journal
    # is rebuilt from the corpus instead. The cursor is kept: the corpus and the
    # journal disagree only past the window sync already scanned, so re-fetching
    # from the top would be wasted work.
    if not fresh and sync_pending_path(temp_dir).exists():
        rebuilt, dropped, corpus_readable = _rebuild_journal_from_corpus(out, journal)
        if not corpus_readable:
            # Same outcome as a normal rebuild, but every record the journal
            # held is gone and nothing was put back. Only the log can tell an
            # operator this differed from a genuine rebuild.
            log.warning(
                "harvest journal discarded, corpus unreadable",
                extra={"extra_data": {
                    "reason": "oai_sync_pending.json",
                    "records": dropped,
                }},
            )
        elif rebuilt:
            log.info(
                "harvest journal rebuilt from corpus",
                extra={"extra_data": {
                    "reason": "oai_sync_pending.json",
                    "records": rebuilt,
                }},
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
        _write(out, json.dumps(items, ensure_ascii=False, indent=2))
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
        _write(out, json.dumps(items, ensure_ascii=False, indent=2))
        _write(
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
            # been fully consumed. `_page_record_count` is None for an injected
            # iterable, so tests fall through to the single flush in `finally`.
            records_in_page = _page_record_count(stream)
            if records_in_page is not None and len(page) >= records_in_page:
                commit_page(scanned)
    finally:
        commit_page(scanned)

    _write(out, json.dumps(items, ensure_ascii=False, indent=2))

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
