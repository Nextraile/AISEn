"""Fakes shared by the service tests that build a FastAPI client."""

import json

import numpy as np
import pytest
from fastapi.testclient import TestClient

from common import bookkeeping

class FakeModel:
    def encode(self, text):
        return np.array([1.0, 0.0])

class FakeCollection:
    """`distances` = cosine distances as returned by ChromaDB (ascending)."""

    metadata = {"hnsw:space": "cosine"}

    def __init__(self, distances, metadatas=None):
        self.distances = distances
        self.metadatas = metadatas

    def query(self, query_embeddings, n_results, include):
        if self.metadatas is not None:
            metas = self.metadatas
        else:
            metas = [
                {
                    "title": f"Judul {i}",
                    "creators": "A, B",
                    "description": f"Abstrak {i}",
                    "url": f"http://x/{i}.pdf",
                    "date": "2021",
                }
                for i in range(len(self.distances))
            ]
        return {"metadatas": [metas], "distances": [self.distances]}

    def count(self):
        return len(self.distances)

def make_client(distances, summarize=None, metadatas=None, raise_server_exceptions=True):
    # TestClient is used WITHOUT `with`, so lifespan (real model + ChromaDB)
    # never runs; the components are replaced with fakes instead.
    from service import main as app
    from service.main import app as api

    app.app.state.model = FakeModel()
    app.app.state.collection = FakeCollection(distances, metadatas)
    app.app.state.summarize = summarize or (lambda q, r: "Ringkasan [1]")
    app._request_limiter.reset()
    app._llm_limiter.reset()
    return TestClient(api, raise_server_exceptions=raise_server_exceptions)

@pytest.fixture(autouse=True)
def _no_history(monkeypatch, tmp_path):
    """Keep /ready deterministic: never read the live TEMP_DIR bookkeeping."""
    from service import main as app

    bookkeeping = tmp_path / "temp"
    monkeypatch.setattr(app, "BOOKKEEPING_DIR", bookkeeping)
    monkeypatch.setattr(app, "HISTORY_PATH", bookkeeping / "history.json")
    monkeypatch.setattr(app, "OAI_SYNC_FAILURE_PATH", bookkeeping / "oai_sync_failure.json")

def _write_sync_failure_marker(tmp_path, monkeypatch):
    from service import main as app

    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    monkeypatch.setattr(app, "BOOKKEEPING_DIR", temp_dir)
    monkeypatch.setattr(app, "OAI_SYNC_FAILURE_PATH", bookkeeping.sync_failure_path(temp_dir))
    monkeypatch.setattr(app, "HISTORY_PATH", bookkeeping.history_path(temp_dir))

    marker = temp_dir / bookkeeping.SYNC_FAILURE_FILENAME
    # Exactly what `_write_sync_failure` in `ingestion/sync_state.py` writes.
    written = {
        "status": "blocked",
        "kind": "oai_record",
        "error_type": "OAIRecordError",
        "error": "OAI_RECORD_BLOCKED: broken record",
        "occurred_at": "2026-12-01T00:00:00+00:00",
    }
    marker.write_text(json.dumps(written, indent=2) + "\n", encoding="utf-8")
    return marker, written
