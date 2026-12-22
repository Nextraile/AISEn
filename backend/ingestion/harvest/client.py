"""The OAI client: page-fetch retries, XML repair, and the record stream."""

from __future__ import annotations

import hashlib
import logging
import time
from typing import Iterable

import requests

from ..support import settings
from . import xml

log = logging.getLogger("aisen.ingest")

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
        repaired, removed = xml._strip_illegal_xml_chars(raw)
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
    """OAI-PMH 2.0 record stream, optionally resumed from a `resumptionToken`."""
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
