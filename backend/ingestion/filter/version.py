"""The version digest both stages key on: `_filter_payload` and `filter_version`."""

from __future__ import annotations

import hashlib
import json

from ..normalize.rules import NORMALIZATION_VERSION, PLACEHOLDER_TEXTS
from .ladder import (
    ADMINISTRATIVE_TITLE_MARKER,
    ADMINISTRATIVE_URL_MARKER,
    FILTER_LADDER_VERSION,
)


# ---- versions --------------------------------------------------------------
def _filter_payload() -> dict:
    """Everything `FILTER_VERSION` covers, as a plain JSON-able object."""
    return {
        "ladder_version": FILTER_LADDER_VERSION,
        "normalization_version": NORMALIZATION_VERSION,
        "placeholder_texts": sorted(PLACEHOLDER_TEXTS),
        "administrative_title_marker": ADMINISTRATIVE_TITLE_MARKER,
        "administrative_url_marker": ADMINISTRATIVE_URL_MARKER,
    }


def filter_version() -> str:
    """16 hex characters over the sorted payload; no environment feeds it.

    Two machines running the same code produce the same value.
    """
    payload = json.dumps(
        _filter_payload(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
