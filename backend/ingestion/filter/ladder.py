"""The six-rule filter ladder: version tag, administrative markers, reasons."""

from __future__ import annotations

# The ladder's version, part of `filter_version()`'s digest. Bump it when the
# rules change: `filter_version()` hashes it, so a rule change without a bump
# would let a stale `filtered.jsonl` and `refined.json` pair pass reconciliation.
# Every version tag in the ingestion code is `<stem>-v<major>`: `normalize-v1`,
# `ladder-v1`, `harvested-v1`, `oai-sha256-v1`.
FILTER_LADDER_VERSION = "ladder-v1"

# The administrative predicates (rule 4). Lowercased comparison on both sides.
ADMINISTRATIVE_TITLE_MARKER = "penilaian sejawat"
ADMINISTRATIVE_URL_MARKER = "peer_review"

# Exactly one reason per record, in ladder order. `None` is a kept
# record. The order here is the order the ladder evaluates in.
FILTER_REASONS = (
    "superseded",
    "deleted",
    "missing_identity",
    "administrative",
    "no_abstract",
    "placeholder_abstract",
)


def _version_key(record: dict) -> str | None:
    """The identity a record's versions share.

    `url:<url>` when the identifier is empty, the identifier otherwise. `None`
    when both are empty: such a record has no identity to resolve, is absent
    from `latest`, and rule 1 is not evaluated for it. Keying a bare `""` would
    put every identifier-less record in one bucket and wrongly supersede all but
    the last.
    """
    identifier = str(record.get("oai_identifier") or "")
    if identifier:
        return identifier
    url = str(record.get("url") or "")
    if url:
        return "url:" + url
    return None


def _receipt_index(record: dict) -> int:
    """The record's `receipt_index` as an int, the one coercion Pass 0 and rule 1 share.

    Pass 0 stores this int; rule 1 must compare the same value. Reading the raw
    field there made a string `"7"` unequal to the stored `7`, so the newest
    version was rejected as `superseded`.
    """
    return int(record.get("receipt_index") or 0)


def _filter_reason(record: dict, latest: dict[str, int]) -> str | None:
    """First matching ladder rule, or `None` for a kept record."""
    key = _version_key(record)
    receipt_index = _receipt_index(record)
    # Rule 1. Not evaluated for an identity-less record: `latest[key]` would
    # raise `KeyError`, and such a record is rule 3's to reject.
    if key is not None:
        if receipt_index != latest.get(key):
            return "superseded"
    if record.get("deleted"):
        return "deleted"
    if key is None:
        return "missing_identity"
    title = str(record.get("title") or "").lower()
    url = str(record.get("url") or "").lower()
    if (
        ADMINISTRATIVE_TITLE_MARKER in title
        or ADMINISTRATIVE_URL_MARKER in url
    ):
        return "administrative"
    state = record.get("abstract_state")
    if state == "absent":
        return "no_abstract"
    if state == "placeholder":
        return "placeholder_abstract"
    return None
