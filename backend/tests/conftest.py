import pytest


@pytest.fixture
def ingest_settings(monkeypatch):
    """Redirect ingestion at a sandbox: replace the active Settings object."""
    def _set(**overrides):
        import dataclasses
        from ingestion import settings as ingestion_settings
        current = dataclasses.replace(ingestion_settings.get(), **overrides)
        monkeypatch.setattr(ingestion_settings, "_current", current)
        return current
    return _set
