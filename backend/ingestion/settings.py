"""Mutable settings shared by the ingestion modules.

`ingest.py` re-exports `SETTINGS` from here. Tests patch either this module
or `ingest.SETTINGS` depending on which one owns the code under test.
"""

from common.config import SETTINGS

_current = SETTINGS


def get():
    """The settings in effect right now. Read this at call time, never at import."""
    return _current


def set_(value):
    """Replace the active settings. Used by tests and by `ingest.py`'s compatibility shim."""
    global _current
    _current = value
    return _current
