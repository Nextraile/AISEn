"""Tests for the service routes in `service.main`."""

import importlib
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from service import main as app
from tests.support.service_fakes import (
    FakeCollection,
    FakeModel,
    _no_history,
    make_client,
)

__all__ = ["_no_history"]

def test_cors_list_follows_environment():
    kwargs = next(
        middleware.kwargs
        for middleware in app.app.user_middleware
        if "allow_origins" in middleware.kwargs
    )
    assert kwargs["allow_origins"] == list(app.SETTINGS.cors_allow_origins)

def test_cors_allows_frontend_from_other_origin(monkeypatch):
    # A configured cross-origin client (the Vite dev server) must pass preflight.
    from common import config as settings

    monkeypatch.setenv("CORS_ALLOW_ORIGINS", "http://localhost:3000")
    try:
        importlib.reload(settings)
        reloaded = importlib.reload(app)
        reloaded.app.state.model = FakeModel()
        reloaded.app.state.collection = FakeCollection([0.1])
        reloaded.app.state.summarize = lambda q, r: "Ringkasan [1]"
        r = TestClient(reloaded.app).options(
            "/api/v1/journals",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert r.status_code == 200
        assert r.headers["access-control-allow-origin"] == "http://localhost:3000"
    finally:
        monkeypatch.delenv("CORS_ALLOW_ORIGINS", raising=False)
        importlib.reload(settings)
        importlib.reload(app)

def test_cors_default_allows_no_origins():
    # F6: a missing default must not open the API to every origin.
    assert app.SETTINGS.cors_allow_origins == ()
    kwargs = next(
        middleware.kwargs
        for middleware in app.app.user_middleware
        if "allow_origins" in middleware.kwargs
    )
    assert kwargs["allow_origins"] == []
    r = make_client([0.1]).options(
        "/api/v1/journals",
        headers={
            "Origin": "http://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert "access-control-allow-origin" not in r.headers

def test_journals_body_validates_against_journals_document():
    from service.schemas import JournalsDocument

    response = make_client([0.1]).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.api+json")
    body = response.json()
    validated = JournalsDocument.model_validate(body)
    assert validated.model_dump(mode="json") == body

def test_full_result_with_summary():
    r = make_client([0.1, 0.2, 0.9]).get(
        "/api/v1/journals", params={"filter[q]": "x", "filter[threshold]": 0.5}
    )
    body = r.json()
    assert body["meta"]["status"] == "full"
    assert body["meta"]["page"]["total"] == 2
    assert body["meta"]["summary"] == "Ringkasan [1]"
    assert body["meta"]["summary_error"] is None
    assert [x["meta"]["rank"] for x in body["data"]] == [1, 2]

def test_llm_failure_falls_back_with_error_message():
    def broken(q, r):
        raise app.LLMError("Kuota habis.")

    body = (
        make_client([0.1, 0.2], summarize=broken)
        .get("/api/v1/journals", params={"filter[q]": "x"})
        .json()
    )
    assert body["meta"]["status"] == "list_only"
    assert body["meta"]["summary"] is None
    assert body["meta"]["summary_error"] == "Kuota habis."
    assert body["meta"]["page"]["total"] == 2

def test_unexpected_error_does_not_leak_details():
    def boom(q, r):
        raise ValueError("rahasia internal")

    body = (
        make_client([0.1], summarize=boom)
        .get("/api/v1/journals", params={"filter[q]": "x"})
        .json()
    )
    assert body["meta"]["status"] == "list_only"
    assert "rahasia" not in body["meta"]["summary_error"]

def test_llm_timeout(monkeypatch):
    # `Settings` is frozen, so the timeout is changed through the environment
    # and a reload rather than by mutating the shared object.
    from threading import Event

    from common import config as settings

    never_set = Event()
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "0.05")
    try:
        importlib.reload(settings)
        reloaded = importlib.reload(app)

        def slow(q, r):
            never_set.wait(timeout=5)
            return "terlambat"

        reloaded.app.state.model = FakeModel()
        reloaded.app.state.collection = FakeCollection([0.1])
        reloaded.app.state.summarize = slow
        body = (
            TestClient(reloaded.app)
            .get("/api/v1/journals", params={"filter[q]": "x"})
            .json()
        )
        assert body["meta"]["status"] == "list_only"
        assert "tepat waktu" in body["meta"]["summary_error"]
    finally:
        monkeypatch.delenv("LLM_TIMEOUT_SECONDS", raising=False)
        importlib.reload(settings)
        importlib.reload(app)

def test_llm_receives_top_k_only():
    received = {}

    def spy(query, results):
        received["n"] = len(results)
        return "ok"

    make_client([0.01 * i for i in range(20)], summarize=spy).get(
        "/api/v1/journals", params={"filter[q]": "x", "filter[threshold]": 0.5}
    )
    assert received["n"] == app.SETTINGS.summary_top_k

def test_health_is_liveness_only():
    # /health must not touch the DB: it backs the Compose healthcheck.
    body = make_client([0.1, 0.2, 0.3]).get("/health").json()
    assert body["status"] == "ok"
    assert body["version"] == app.APP_VERSION
    assert "documents" not in body

def test_ready_reports_a_usable_index(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    response = make_client([0.1, 0.2, 0.3]).get("/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["documents"] == 3
    assert body["metric"] == "cosine"
    assert body["llm_configured"] is False
    assert body["problems"] == []

def test_ready_flags_llm_configured(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GEMINI_MODEL", "m")
    assert make_client([0.1]).get("/ready").json()["llm_configured"] is True

def test_ready_hides_underlying_collection_exception_text():
    # A broken collection must not echo its exception text to /ready callers.
    class BrokenCollection(FakeCollection):
        def count(self):
            raise RuntimeError("SECRET-DETAIL")

    client = make_client([0.1])
    app.app.state.collection = BrokenCollection([0.1])

    response = client.get("/ready")

    assert response.status_code == 503
    body = response.text
    assert "SECRET-DETAIL" not in body
    assert any("unavailable" in problem for problem in response.json()["problems"])

def test_ready_rejects_an_empty_collection():
    empty = make_client([]).get("/ready")
    assert empty.status_code == 503
    assert any("empty" in problem for problem in empty.json()["problems"])

def test_ready_rejects_a_non_cosine_index():
    class WrongMetric(FakeCollection):
        metadata = {"hnsw:space": "l2"}

    client = make_client([0.1])
    app.app.state.collection = WrongMetric([0.1])
    body = client.get("/ready").json()
    assert any("cosine" in problem for problem in body["problems"])

def test_startup_fails_clearly_when_collection_missing(tmp_path, monkeypatch):
    from common import config as settings

    monkeypatch.setenv("CHROMA_DB_PATH", str(tmp_path / "missing"))
    try:
        importlib.reload(settings)
        reloaded = importlib.reload(app)
        with pytest.raises(RuntimeError, match="was not found"):
            with TestClient(reloaded.app):
                pass
    finally:
        monkeypatch.delenv("CHROMA_DB_PATH", raising=False)
        importlib.reload(settings)
        importlib.reload(app)

def test_startup_warns_when_collection_embed_dtype_differs(monkeypatch, caplog):
    from common.device import concrete_dtype_name

    resolved = concrete_dtype_name(app.SETTINGS.embed_dtype, "cpu")
    recorded = "float16" if resolved != "float16" else "float32"

    class MismatchedDtype(FakeCollection):
        metadata = {
            "hnsw:space": "cosine",
            "embedding_model": app.SETTINGS.model_name,
            "embed_dtype": recorded,
        }

    class Client:
        def __init__(self, path):
            pass

        def get_collection(self, name):
            return MismatchedDtype([0.1])

    monkeypatch.setattr(app.chromadb, "PersistentClient", Client)

    with caplog.at_level("WARNING"):
        app._open_collection(app.app)

    warnings = [
        record for record in caplog.records
        if getattr(record, "event", None) == "service_collection_dtype_mismatch"
    ]
    assert len(warnings) == 1
    assert warnings[0].extra_data["built_with"] == recorded
    assert "weight dtype" in warnings[0].getMessage()


def test_startup_warns_when_collection_window_differs(monkeypatch, caplog):
    recorded = app.SETTINGS.embed_max_seq_length + 512

    class MismatchedWindow(FakeCollection):
        metadata = {
            "hnsw:space": "cosine",
            "embedding_model": app.SETTINGS.model_name,
            "embed_max_seq_length": recorded,
        }

    class Client:
        def __init__(self, path):
            pass

        def get_collection(self, name):
            return MismatchedWindow([0.1])

    monkeypatch.setattr(app.chromadb, "PersistentClient", Client)

    with caplog.at_level("WARNING"):
        app._open_collection(app.app)

    warnings = [
        record for record in caplog.records
        if getattr(record, "event", None) == "service_collection_window_mismatch"
    ]
    assert len(warnings) == 1
    assert warnings[0].extra_data["built_with"] == recorded
    assert "token window" in warnings[0].getMessage()


def test_load_model_passes_the_resolved_device(monkeypatch):
    # The API embeds queries with the same model, so it must honour the same
    # setting. Loading it without the resolved device would silently ignore
    # EMBED_DEVICE, and the window/dtype would go unreported.
    from types import SimpleNamespace

    from common.model_loader import LoadedModel

    recorded = {}
    model = object()

    def fake_loader(model_name, **kwargs):
        recorded["name"] = model_name
        recorded.update(kwargs)
        return LoadedModel(
            model=model, device="cuda", dtype="float16", window=(128, 514)
        )

    monkeypatch.setattr(app, "load_embedding_model", fake_loader)

    target = SimpleNamespace(state=SimpleNamespace())
    app._load_model(target)

    assert recorded["name"] == app.SETTINGS.model_name
    assert recorded["requested_device"] == app.SETTINGS.embed_device
    assert recorded["requested_dtype"] == app.SETTINGS.embed_dtype
    assert recorded["max_seq_length"] == app.SETTINGS.embed_max_seq_length
    assert target.state.model is model
    assert target.state.model_window == (128, 514)
    assert target.state.model_dtype == "float16"

def test_load_model_logs_the_model_window(monkeypatch, caplog):
    # The operator needs both numbers where the model is loaded: the window
    # `encode()` truncates at, and the encoder's positional budget.
    from types import SimpleNamespace

    from common.model_loader import LoadedModel

    def fake_loader(model_name, **kwargs):
        return LoadedModel(
            model=object(), device="cpu", dtype="float32", window=(128, 514)
        )

    monkeypatch.setattr(app, "load_embedding_model", fake_loader)

    target = SimpleNamespace(state=SimpleNamespace())
    with caplog.at_level("INFO"):
        app._load_model(target)

    record = next(
        r for r in caplog.records if r.getMessage() == "model ready"
    )
    assert record.extra_data["dtype"] == "float32"
    assert record.extra_data["max_seq_length"] == 128
    assert record.extra_data["max_position_embeddings"] == 514

def test_ready_reports_the_model_window(monkeypatch):
    # The pair is set once at load; /ready only reads it back.
    client = make_client([0.1])
    monkeypatch.setattr(app.app.state, "model_window", (128, 514), raising=False)

    body = client.get("/ready").json()

    assert body["max_seq_length"] == 128
    assert body["max_position_embeddings"] == 514

def test_ready_reports_null_model_window_when_not_set(monkeypatch):
    # Code that assigns `app.state.model` directly never sets the pair; both
    # keys must still be present, null, and must not make readiness fail.
    client = make_client([0.1])
    monkeypatch.delattr(app.app.state, "model_window", raising=False)

    body = client.get("/ready").json()

    assert body["max_seq_length"] is None
    assert body["max_position_embeddings"] is None
    assert body["problems"] == []

def test_journals_success_media_type():
    client = make_client([0.1], raise_server_exceptions=False)
    ok = client.get("/api/v1/journals", params={"filter[q]": "x"})
    assert ok.status_code == 200
    assert ok.headers["content-type"].startswith("application/vnd.api+json")

    bad = client.get("/api/v1/journals", params={"filter[q]": ""})
    assert bad.status_code == 422
    assert bad.headers["content-type"].startswith("application/vnd.api+json")

def test_journals_page_size_default_and_cap():
    client = make_client(
        [0.01 * i for i in range(5)], raise_server_exceptions=False
    )
    cap = app.SETTINGS.n_results

    zero = client.get(
        "/api/v1/journals", params={"filter[q]": "x", "page[size]": 0}
    )
    assert zero.status_code == 422

    over = client.get(
        "/api/v1/journals", params={"filter[q]": "x", "page[size]": cap + 1}
    )
    assert over.status_code == 422

    one = client.get(
        "/api/v1/journals", params={"filter[q]": "x", "page[size]": 1}
    )
    assert one.status_code == 200

    default = client.get("/api/v1/journals", params={"filter[q]": "x"})
    assert default.status_code == 200
    assert default.json()["meta"]["page"]["size"] == 10

def test_journals_rank_is_global_across_pages():
    client = make_client([0.01 * i for i in range(6)])
    first = client.get(
        "/api/v1/journals",
        params={"filter[q]": "x", "filter[threshold]": 0.5, "page[size]": 2},
    ).json()
    second = client.get(
        "/api/v1/journals",
        params={
            "filter[q]": "x",
            "filter[threshold]": 0.5,
            "page[size]": 2,
            "page[number]": 2,
        },
    ).json()

    assert len(first["data"]) == 2 and len(second["data"]) == 2
    assert first["data"][0]["meta"]["rank"] == 1
    assert second["data"][0]["meta"]["rank"] == first["meta"]["page"]["size"] + 1
    assert [r["meta"]["rank"] for r in first["data"] + second["data"]] == [1, 2, 3, 4]

def test_journals_summary_built_over_whole_filtered_set():
    seen = {}

    def spy(query, results):
        seen["ranks"] = [r.rank for r in results]
        return "ok"

    body = make_client([0.01 * i for i in range(5)], summarize=spy).get(
        "/api/v1/journals",
        params={"filter[q]": "x", "filter[threshold]": 0.5, "page[size]": 2},
    ).json()

    # The page holds two resources, but the summary sees every filtered result.
    assert len(body["data"]) == 2
    assert body["meta"]["page"]["total"] == 5
    assert seen["ranks"] == [1, 2, 3, 4, 5]

def test_journals_no_results_is_empty_200():
    # distance 0.9 -> similarity 0.1, below the 0.5 threshold.
    r = make_client([0.9]).get(
        "/api/v1/journals", params={"filter[q]": "x", "filter[threshold]": 0.5}
    )
    body = r.json()
    assert r.status_code == 200
    assert body["data"] == []
    assert body["meta"]["status"] == "no_results"
    assert body["meta"]["best_score"] == 0.1

def test_journals_data_and_errors_never_coexist():
    client = make_client([0.1], raise_server_exceptions=False)
    responses = [
        client.get("/api/v1/journals", params={"filter[q]": "x"}),
        client.get("/api/v1/journals", params={"filter[q]": ""}),
        client.get(
            "/api/v1/journals",
            params={"filter[q]": "x"},
            headers={"Content-Type": "application/vnd.api+json; charset=utf-8"},
        ),
        make_client(
            [0.1], metadatas=[{"title": "Hanya judul"}],
            raise_server_exceptions=False,
        ).get("/api/v1/journals", params={"filter[q]": "x"}),
    ]
    for response in responses:
        body = response.json()
        assert not ("data" in body and "errors" in body), response.status_code
