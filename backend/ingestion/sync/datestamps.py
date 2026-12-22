"""OAI-PMH 2.0 datestamp parsing, formatting, and window overlap.

The sync window is expressed in the granularity the endpoint advertises, so
these four helpers turn that granularity into a parsed instant, a formatted
string, or the one-unit step the overlap uses.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

OAI_DAY_GRANULARITY = "YYYY-MM-DD"
OAI_SECOND_GRANULARITY = "YYYY-MM-DDThh:mm:ssZ"


def _parse_oai_datestamp(value: str, granularity: str) -> datetime:
    """Parse a datestamp using the granularity advertised by Identify."""
    if granularity == OAI_DAY_GRANULARITY:
        parsed = datetime.strptime(value, "%Y-%m-%d")
    elif granularity == OAI_SECOND_GRANULARITY:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    else:
        raise ValueError(f"Unsupported OAI-PMH 2.0 granularity: {granularity!r}")
    return parsed.replace(tzinfo=timezone.utc)


def _format_oai_datestamp(value: datetime, granularity: str) -> str:
    """Format an aware datetime as the endpoint's advertised OAI datestamp."""
    if value.tzinfo is None:
        raise ValueError("OAI-PMH 2.0 datestamps must be timezone-aware.")
    utc_value = value.astimezone(timezone.utc)
    if granularity == OAI_DAY_GRANULARITY:
        return utc_value.strftime("%Y-%m-%d")
    if granularity == OAI_SECOND_GRANULARITY:
        return utc_value.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    raise ValueError(f"Unsupported OAI-PMH 2.0 granularity: {granularity!r}")


def _granularity_unit(granularity: str) -> timedelta:
    """The one-unit overlap the window uses (`from = last - one unit`)."""
    if granularity == OAI_DAY_GRANULARITY:
        return timedelta(days=1)
    if granularity == OAI_SECOND_GRANULARITY:
        return timedelta(seconds=1)
    raise ValueError(f"Unsupported OAI-PMH 2.0 granularity: {granularity!r}")


def _latest_datestamp(items: list[dict], granularity: str) -> datetime | None:
    """The newest `oai_datestamp` in `items`, or None if none parses.

    A datestamp that does not parse is skipped rather than fatal: the artifact
    is the input here, and one bad value must not make the window unusable.
    """
    latest: datetime | None = None
    for item in items:
        value = str(item.get("oai_datestamp") or "").strip()
        if not value:
            continue
        try:
            parsed = _parse_oai_datestamp(value, granularity)
        except ValueError:
            continue
        if latest is None or parsed > latest:
            latest = parsed
    return latest
