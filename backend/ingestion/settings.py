"""Mutable settings shared by the ingestion modules.

`SETTINGS` here is the initial value; `get()` returns the active one. Tests
patch this module's `_current` to redirect ingestion at a sandbox directory.
"""

from common.config import SETTINGS

_current = SETTINGS


def get():
    """The settings in effect right now. Read this at call time, never at import."""
    return _current


def set_(value):
    """Replace active settings. No caller in `backend/` today; tests patch `_current` directly."""
    global _current
    _current = value
    return _current
