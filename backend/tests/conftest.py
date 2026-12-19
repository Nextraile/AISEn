import numpy as np
import pytest
from fastapi.testclient import TestClient


class _FakeModel:
    def encode(self, text):
        return np.array([1.0, 0.0])


class _FakeCollection:
    metadata = {"hnsw:space": "cosine"}

    def __init__(self, distances):
        self.distances = distances

    def query(self, query_embeddings, n_results, include):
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


@pytest.fixture
def make_api_client(monkeypatch, tmp_path):
    """Return a factory building a TestClient with fake state and sandboxed paths."""
    from service import main as app

    bookkeeping = tmp_path / "temp"
    monkeypatch.setattr(app, "BOOKKEEPING_DIR", bookkeeping)
    monkeypatch.setattr(app, "HISTORY_PATH", bookkeeping / "history.json")
    monkeypatch.setattr(
        app, "OAI_SYNC_FAILURE_PATH", bookkeeping / "oai_sync_failure.json"
    )

    def _make(distances=(0.1,)):
        app.app.state.model = _FakeModel()
        app.app.state.collection = _FakeCollection(list(distances))
        app.app.state.summarize = lambda q, r: "Ringkasan [1]"
        return TestClient(app.app)

    return _make


@pytest.fixture
def ingest_settings(monkeypatch):
    """Redirect ingestion at a sandbox: replace the active Settings object."""
    def _set(**overrides):
        import dataclasses
        from ingestion.support import settings as ingestion_settings
        current = dataclasses.replace(ingestion_settings.get(), **overrides)
        monkeypatch.setattr(ingestion_settings, "_current", current)
        return current
    return _set
