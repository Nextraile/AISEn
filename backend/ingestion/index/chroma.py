"""Chroma client, embedding-model loader and embedding-device imports: the one
patch point.

Everything else in the `index` package reaches `chromadb`, `load_embedding_model`
and `resolve_device` through this module (`chroma.chromadb.PersistentClient(...)`,
`chroma.load_embedding_model(...)`), so tests patch them here.
"""

from __future__ import annotations

import chromadb

from common.device import resolve_device
from common.model_loader import load_embedding_model

__all__ = ["chromadb", "load_embedding_model", "resolve_device"]
