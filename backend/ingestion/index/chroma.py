"""Chroma client and embedding-device imports: the one patch point.

Everything else in the `index` package reaches `chromadb` and `resolve_device`
through this module (`chroma.chromadb.PersistentClient(...)`,
`chroma.resolve_device(...)`), so tests patch them here.
"""

from __future__ import annotations

import chromadb

from common.device import resolve_device

__all__ = ["chromadb", "resolve_device"]
