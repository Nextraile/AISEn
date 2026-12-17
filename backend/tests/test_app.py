import json
from pathlib import Path
from urllib.parse import unquote

import numpy as np
import pytest
from fastapi.testclient import TestClient
from google.genai import errors as genai_errors

from common import bookkeeping
from common.config import SETTINGS
from ingestion.support import paths as ingestion_paths
from service import main as app
from service.main import app as api
from service.watch import loop, notify
from service.search.ratelimit import SlidingWindowLimiter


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
    app.app.state.model = FakeModel()
    app.app.state.collection = FakeCollection(distances, metadatas)
    app.app.state.summarize = summarize or (lambda q, r: "Ringkasan [1]")
    app._request_limiter.reset()
    app._llm_limiter.reset()
    return TestClient(api, raise_server_exceptions=raise_server_exceptions)


@pytest.fixture(autouse=True)
def _no_history(monkeypatch, tmp_path):
    """Keep /ready deterministic: never read the live TEMP_DIR bookkeeping."""
    bookkeeping = tmp_path / "temp"
    monkeypatch.setattr(app, "BOOKKEEPING_DIR", bookkeeping)
    monkeypatch.setattr(app, "HISTORY_PATH", bookkeeping / "history.json")
    monkeypatch.setattr(app, "OAI_SYNC_FAILURE_PATH", bookkeeping / "oai_sync_failure.json")


# ---------- input validation ----------
@pytest.mark.parametrize(
    "params",
    [
        {"filter[q]": ""},
        {"filter[q]": "   "},
        {"filter[q]": "kemiskinan", "filter[threshold]": app.THRESHOLD_MAX + 0.01},
        {"filter[q]": "kemiskinan", "filter[threshold]": app.THRESHOLD_MIN - 0.01},
        {},
    ],
)
def test_invalid_input_rejected(params):
    assert make_client([0.1]).get("/api/v1/journals", params=params).status_code == 422


def test_query_longer_than_512_rejected():
    response = make_client([0.1]).get("/api/v1/journals", params={"filter[q]": "a" * 513})
    assert response.status_code == 422
    assert response.json()["errors"][0]["source"]["pointer"] == "/filter/q"


def test_query_of_exactly_512_accepted():
    response = make_client([0.1]).get("/api/v1/journals", params={"filter[q]": "a" * 512})
    assert response.status_code == 200


# ---------- configuration through the environment ----------
def test_threshold_bounds_from_environment_are_used(monkeypatch):
    # The threshold bounds are now a deployment setting, not a dead constant.
    # Pydantic validates `ge`/`le` when the class is created, so the modules are
    # reloaded with the new environment: that is what proves the env value
    # actually reaches the request.
    import importlib

    from common import config as settings
    from service.jsonapi import params as jsonapi
    from service.search import hints, prompt

    monkeypatch.setenv("THRESHOLD_MIN", "0.4")
    monkeypatch.setenv("THRESHOLD_MAX", "0.5")
    monkeypatch.setenv("THRESHOLD_DEFAULT", "0.45")
    try:
        importlib.reload(settings)
        # `JournalParams` bounds live in `service.jsonapi.params` and are
        # captured at import, so it must reload with the new settings like
        # `app` does.
        importlib.reload(jsonapi)
        reloaded = importlib.reload(app)
        # `_summarize` reads `SETTINGS.summary_top_k` from `service.search.hints`,
        # so that module must reload too or it keeps the stale object.
        importlib.reload(hints)
        importlib.reload(prompt)
        reloaded.app.state.model = FakeModel()
        reloaded.app.state.collection = FakeCollection([0.1])
        reloaded.app.state.summarize = lambda q, r: "Ringkasan [1]"
        client = TestClient(reloaded.app)
        assert (
            client.get(
                "/api/v1/journals",
                params={"filter[q]": "x", "filter[threshold]": 0.45},
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/v1/journals",
                params={"filter[q]": "x", "filter[threshold]": 0.7},
            ).status_code
            == 422
        )
    finally:
        for name in ("THRESHOLD_MIN", "THRESHOLD_MAX", "THRESHOLD_DEFAULT"):
            monkeypatch.delenv(name, raising=False)
        importlib.reload(settings)
        importlib.reload(jsonapi)  # restore the module to its default state
        importlib.reload(app)  # restore the module to its default state
        importlib.reload(hints)
        importlib.reload(prompt)


def test_n_results_from_environment_is_used(monkeypatch):
    # `from common.config import SETTINGS` binds the object at import time, so
    # changing os.environ alone is not enough: the module must be reloaded too.
    # This is the order uvicorn/Compose use when the process really starts.
    import importlib

    from common import config as settings

    monkeypatch.setenv("SEARCH_N_RESULTS", "7")
    try:
        importlib.reload(settings)
        reloaded = importlib.reload(app)

        seen = {}

        class RecordingCollection(FakeCollection):
            def query(self, query_embeddings, n_results, include):
                seen["n_results"] = n_results
                return super().query(query_embeddings, n_results, include)

        reloaded.app.state.model = FakeModel()
        reloaded.app.state.collection = RecordingCollection([0.9])
        reloaded.app.state.summarize = lambda q, r: "Ringkasan [1]"
        TestClient(reloaded.app).get(
            "/api/v1/journals", params={"filter[q]": "x"}
        )

        assert reloaded.SETTINGS.n_results == 7
        assert seen["n_results"] == 7
    finally:
        monkeypatch.delenv("SEARCH_N_RESULTS", raising=False)
        importlib.reload(settings)
        importlib.reload(app)


def test_cors_list_follows_environment():
    kwargs = next(
        middleware.kwargs
        for middleware in app.app.user_middleware
        if "allow_origins" in middleware.kwargs
    )
    assert kwargs["allow_origins"] == list(app.SETTINGS.cors_allow_origins)


def test_threshold_at_bounds_accepted():
    c = make_client([0.1])
    for t in (app.THRESHOLD_MIN, app.THRESHOLD_MAX):
        assert (
            c.get(
                "/api/v1/journals",
                params={"filter[q]": "x", "filter[threshold]": t},
            ).status_code
            == 200
        )


# ---------- threshold: higher means stricter ----------
def test_higher_threshold_returns_fewer_results():
    c = make_client([0.1, 0.3, 0.5, 0.7])  # similarity 0.9, 0.7, 0.5, 0.3
    loose = c.get(
        "/api/v1/journals", params={"filter[q]": "x", "filter[threshold]": 0.3}
    ).json()
    strict = c.get(
        "/api/v1/journals", params={"filter[q]": "x", "filter[threshold]": 0.7}
    ).json()
    assert loose["meta"]["page"]["total"] == 4
    assert strict["meta"]["page"]["total"] == 2
    assert [r["meta"]["score"] for r in strict["data"]] == [0.9, 0.7]


def test_similarity_equal_to_threshold_still_passes():
    # distance 0.3 -> similarity 0.7; the float 1-0.3 must still pass at 0.7
    r = make_client([0.3]).get(
        "/api/v1/journals", params={"filter[q]": "x", "filter[threshold]": 0.7}
    )
    assert r.json()["meta"]["page"]["total"] == 1


# ---------- the three response paths ----------
def test_no_result_includes_guidance():
    r = make_client([0.9, 0.8]).get(
        "/api/v1/journals", params={"filter[q]": "x", "filter[threshold]": 0.5}
    )
    body = r.json()
    assert r.status_code == 200
    assert body["meta"]["status"] == "no_results"
    assert body["meta"]["page"]["total"] == 0 and body["data"] == []
    assert body["meta"]["guidance"] and body["meta"]["summary"] is None


def test_default_threshold_filters_at_measured_boundary():
    # distance 0.35 -> similarity 0.65: passes the calibrated default (0.60).
    body = make_client([0.35]).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    ).json()
    assert body["meta"]["threshold"] == app.THRESHOLD_DEFAULT
    assert body["meta"]["page"]["total"] == 1


def test_default_threshold_rejects_score_below_it():
    # distance 0.45 -> similarity 0.55: below the 0.60 default, so the result is
    # empty. This is the measured boundary: off-topic noise tops out at 0.559.
    body = make_client([0.45]).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    ).json()
    assert body["meta"]["threshold"] == app.THRESHOLD_DEFAULT
    assert body["meta"]["status"] == "no_results"


def test_no_results_report_best_score():
    # distance 0.9 -> similarity 0.099...; threshold 0.5 passes nothing.
    body = make_client([0.9]).get(
        "/api/v1/journals", params={"filter[q]": "x", "filter[threshold]": 0.5}
    ).json()
    assert body["meta"]["best_score"] == 0.1
    assert "ambang kemiripan 0.50" in body["meta"]["guidance"][0]
    assert "0.10" in body["meta"]["guidance"][1]
    # Relevance is not negotiable: never suggest lowering the threshold.
    assert not any("turunkan threshold" in a.lower() for a in body["meta"]["guidance"])


def test_cors_allows_frontend_from_other_origin(monkeypatch):
    # A configured cross-origin client (the Vite dev server) must pass preflight.
    import importlib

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


def test_empty_db_does_not_suggest_lowering_threshold():
    body = make_client([]).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    ).json()
    assert body["meta"]["status"] == "no_results"
    assert body["meta"]["best_score"] is None
    assert "Belum ada dokumen" in body["meta"]["guidance"][0]


def test_metadata_without_identity_is_a_500():
    # A row with neither oai_identifier nor url is a server-side fault, not a skip.
    r = make_client([0.1], metadatas=[{"title": "Hanya judul"}]).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    )
    assert r.status_code == 500
    assert r.headers["content-type"] == "application/vnd.api+json"
    body = r.json()
    assert body["errors"][0]["code"] == "missing_identity"
    assert "data" not in body


def test_none_metadata_is_a_500():
    # Chroma returns metadata=None for a document with no metadata at all.
    r = make_client([0.1], metadatas=[None]).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    )
    assert r.status_code == 500
    assert r.headers["content-type"] == "application/vnd.api+json"
    body = r.json()
    assert body["errors"][0]["code"] == "missing_identity"
    assert "data" not in body


def test_full_result_leaves_best_score_empty():
    body = make_client([0.1]).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    ).json()
    assert body["meta"]["best_score"] is None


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
    import importlib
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


# ---------- LLM: configuration, errors, citations ----------
def test_llm_not_configured(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    with pytest.raises(app.LLMError, match="belum dikonfigurasi"):
        app.summarize_with_llm("x", [])


class _FakeModels:
    def __init__(self, behavior):
        self.behavior = behavior

    def generate_content(self, model, contents):
        return self.behavior()


class _FakeClient:
    def __init__(self, behavior):
        self.models = _FakeModels(behavior)


def _patch_client(monkeypatch, behavior):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GEMINI_MODEL", "m")
    from google import genai

    monkeypatch.setattr(genai, "Client", lambda api_key: _FakeClient(behavior))


def _results(n):
    return [
        app.SearchResult(
            rank=i,
            score=0.9,
            title=f"J{i}",
            authors="A",
            abstract="d",
            url="u",
            date="2021",
        )
        for i in range(1, n + 1)
    ]


def test_llm_429_becomes_quota_message(monkeypatch):
    def raise_429():
        raise genai_errors.APIError(429, {"error": {"message": "quota"}})

    _patch_client(monkeypatch, raise_429)
    with pytest.raises(app.LLMError, match="Kuota"):
        app.summarize_with_llm("x", _results(2))


def test_llm_404_points_at_model_setting(monkeypatch):
    # A 404 usually means GEMINI_MODEL is wrong; the message must point there.
    def raise_404():
        raise genai_errors.APIError(404, {"error": {"message": "model not found"}})

    _patch_client(monkeypatch, raise_404)
    with pytest.raises(app.LLMError, match="GEMINI_MODEL"):
        app.summarize_with_llm("x", _results(2))


def test_llm_empty_text_counts_as_failure(monkeypatch):
    class Resp:
        text = "   "

    _patch_client(monkeypatch, lambda: Resp())
    with pytest.raises(app.LLMError, match="tidak menghasilkan"):
        app.summarize_with_llm("x", _results(2))


def test_llm_success_and_invalid_citations_dropped(monkeypatch):
    class Resp:
        text = "Kemiskinan menurun [1][2]. Klaim lain [7]."

    _patch_client(monkeypatch, lambda: Resp())
    out = app.summarize_with_llm("x", _results(2))
    assert "[1]" in out and "[2]" in out
    assert "[7]" not in out


def test_combined_citations_are_split():
    # The model sometimes still writes [1, 2, 3]; the UI needs [1] [2] [3].
    out = app.sanitize_citations("A [1, 2, 3]. B [7].", {1, 2, 3})
    assert "[1] [2] [3]" in out
    assert "[7]" not in out
    assert "[1, 2, 3]" not in out


def test_prompt_contains_citation_rule_and_sources():
    prompt = app.build_prompt("kemiskinan", _results(2))
    assert "kemiskinan" in prompt
    assert "[1]" in prompt and "[2]" in prompt
    assert "180 kata" in prompt
    assert "jangan digabung" in prompt


# ---------- misc ----------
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


def test_ready_reports_the_last_successful_ingest(tmp_path, monkeypatch):
    history = tmp_path / "history.json"
    history.write_text(
        "\n".join(
            [
                '{"status": "ok", "records_harvested": 200, "resume_from": null}',
                '{"status": "ok", "records_harvested": 500, "resume_from": {"records": 200}}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(app, "HISTORY_PATH", history)

    body = make_client([0.1]).get("/ready").json()

    assert body["problems"] == []
    # The most recent run, not the first one.
    assert body["last_ingest"]["records_harvested"] == 500
    assert body["last_ingest"]["resume_from"] == {"records": 200}


def test_ready_skips_a_torn_final_line(tmp_path, monkeypatch):
    # An append interrupted mid-line must not be read as an ingest record.
    history = tmp_path / "history.json"
    history.write_text(
        '{"status": "ok", "records_harvested": 500}\n{"status": "ok", "records_har',
        encoding="utf-8",
    )
    monkeypatch.setattr(app, "HISTORY_PATH", history)

    body = make_client([0.1]).get("/ready").json()

    assert body["problems"] == []
    assert body["last_ingest"]["records_harvested"] == 500


def test_ready_exposes_blocked_oai_sync_without_failing_search_readiness(tmp_path, monkeypatch):
    marker = tmp_path / "oai_sync_failure.json"
    failure = {
        "status": "blocked",
        "kind": "oai_record",
        "error_type": "OAIRecordError",
        "error": "OAI_RECORD_BLOCKED: broken record",
        "occurred_at": "2026-11-30T00:00:00+00:00",
    }
    marker.write_text(json.dumps(failure), encoding="utf-8")
    monkeypatch.setattr(app, "OAI_SYNC_FAILURE_PATH", marker)

    response = make_client([0.1]).get("/ready")

    assert response.status_code == 200
    assert response.json()["problems"] == []
    assert response.json()["oai_sync_failure"] == failure


def test_ready_reports_no_oai_sync_failure_when_marker_is_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(
        app, "OAI_SYNC_FAILURE_PATH", tmp_path / "oai_sync_failure.json"
    )
    body = make_client([0.1]).get("/ready").json()
    assert body["oai_sync_failure"] is None


def test_ready_without_history_has_no_last_ingest(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "HISTORY_PATH", tmp_path / "history.json")
    body = make_client([0.1]).get("/ready").json()
    assert body["last_ingest"] is None


# ---------- run bookkeeping follows TEMP_DIR ----------
def test_app_and_ingestion_share_one_definition_of_the_bookkeeping_paths():
    # The serving image ships no `ingestion/` package, so these used to be two
    # spellings kept honest by a test. They now come from one module: assert the
    # API constants and `ingestion.paths` both equal that module's answer, and
    # read the filenames from it rather than re-spelling them here.
    base = app.BOOKKEEPING_DIR

    assert app.HISTORY_PATH == bookkeeping.history_path(base)
    assert app.HISTORY_PATH == ingestion_paths.history_path(base)
    assert app.OAI_SYNC_FAILURE_PATH == bookkeeping.sync_failure_path(base)
    assert app.OAI_SYNC_FAILURE_PATH == ingestion_paths.sync_failure_path(base)
    assert app.HISTORY_PATH == base / bookkeeping.HISTORY_FILENAME
    assert app.OAI_SYNC_FAILURE_PATH == base / bookkeeping.SYNC_FAILURE_FILENAME


def test_bookkeeping_paths_resolve_under_temp_dir_default_and_explicit(tmp_path):
    # One place pins all three names: the default (configured `TEMP_DIR`) and an
    # explicit override, for the shared module and both callers.
    default_dir = Path(SETTINGS.temp_dir)
    scratch = tmp_path / "scratch"

    for temp_dir, base in ((None, default_dir), (scratch, scratch)):
        assert bookkeeping.history_path(temp_dir) == base / bookkeeping.HISTORY_FILENAME
        assert bookkeeping.run_marker_path(temp_dir) == base / bookkeeping.RUN_MARKER_FILENAME
        assert bookkeeping.sync_failure_path(temp_dir) == base / bookkeeping.SYNC_FAILURE_FILENAME
        assert ingestion_paths.history_path(temp_dir) == base / bookkeeping.HISTORY_FILENAME
        assert ingestion_paths.run_marker_path(temp_dir) == base / bookkeeping.RUN_MARKER_FILENAME
        assert ingestion_paths.sync_failure_path(temp_dir) == base / bookkeeping.SYNC_FAILURE_FILENAME


def test_temp_dir_env_puts_ready_and_cli_on_the_same_marker_file(tmp_path, monkeypatch):
    # Compose sets `TEMP_DIR` and bind-mounts one `../data` for both services,
    # so the marker the CLI writes must be the file `/ready` reads. Both resolve
    # through `common/bookkeeping.py`; reload with the env value in place, the
    # order Compose starts a process, and assert the two agree.
    import importlib

    from common import config as settings

    temp_dir = tmp_path / "compose-temp"
    monkeypatch.setenv("TEMP_DIR", str(temp_dir))
    try:
        importlib.reload(settings)
        reloaded = importlib.reload(app)

        assert reloaded.OAI_SYNC_FAILURE_PATH == bookkeeping.sync_failure_path(temp_dir)
        assert reloaded.OAI_SYNC_FAILURE_PATH == ingestion_paths.sync_failure_path(temp_dir)
        assert reloaded.OAI_SYNC_FAILURE_PATH == temp_dir / bookkeeping.SYNC_FAILURE_FILENAME
    finally:
        monkeypatch.delenv("TEMP_DIR", raising=False)
        importlib.reload(settings)
        importlib.reload(app)



def test_ready_reports_last_ingest_wherever_history_path_points(tmp_path, monkeypatch):
    # `/ready` follows the configured path, not a hardcoded `data/` location.
    elsewhere = tmp_path / "scratch-temp"
    elsewhere.mkdir()
    history = elsewhere / "history.json"
    history.write_text(
        '{"status": "ok", "records_harvested": 42, "resume_from": null}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(app, "HISTORY_PATH", history)

    body = make_client([0.1]).get("/ready").json()

    assert body["problems"] == []
    assert body["last_ingest"]["records_harvested"] == 42


# ---------- the sync-failure marker end to end ----------
def _write_sync_failure_marker(tmp_path, monkeypatch):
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


def test_real_marker_file_surfaces_on_ready(tmp_path, monkeypatch):
    # commit 1c02f30 moved `oai_sync_failure.json` from the ingest JSON's parent
    # to `TEMP_DIR`, behind `common/bookkeeping.py`. Nothing proved afterwards
    # that the file the CLI writes is the one `/ready` reads and the watcher
    # alerts on: every watcher test handed a dict straight to
    # `_observe_sync_failure`. This drives a real file through the chain.
    _marker, written = _write_sync_failure_marker(tmp_path, monkeypatch)

    body = make_client([0.1]).get("/ready").json()
    assert body["problems"] == []
    assert body["oai_sync_failure"] == written


def test_real_marker_file_notifies_the_watcher(tmp_path, monkeypatch):
    _write_sync_failure_marker(tmp_path, monkeypatch)
    body = make_client([0.1]).get("/ready").json()

    messages = []
    monkeypatch.setattr(notify, "notify", messages.append)

    signature = loop._observe_sync_failure(body["oai_sync_failure"], None)
    assert signature is not None
    assert len(messages) == 1 and "BLOCKED" in messages[0]


def test_unlinking_the_marker_clears_it_from_ready(tmp_path, monkeypatch):
    # A successful sync unlinks the marker (`_clear_sync_failure`).
    marker, _written = _write_sync_failure_marker(tmp_path, monkeypatch)

    marker.unlink()
    body = make_client([0.1]).get("/ready").json()
    assert body["oai_sync_failure"] is None


def test_cleared_marker_stops_the_watcher(tmp_path, monkeypatch):
    _marker, _written = _write_sync_failure_marker(tmp_path, monkeypatch)
    body = make_client([0.1]).get("/ready").json()
    messages = []
    monkeypatch.setattr(notify, "notify", messages.append)
    signature = loop._observe_sync_failure(body["oai_sync_failure"], None)

    assert loop._observe_sync_failure(None, signature) is None
    assert len(messages) == 2 and "cleared" in messages[1].lower()


def test_request_id_is_echoed():
    response = make_client([0.1]).get("/health", headers={"X-Request-ID": "abc123"})
    assert response.headers["X-Request-ID"] == "abc123"


def test_invalid_request_id_is_not_echoed():
    response = make_client([0.1]).get("/health", headers={"X-Request-ID": "bad id!"})
    assert response.headers["X-Request-ID"] != "bad id!"
    assert response.headers["X-Request-ID"]


def test_security_headers_on_health():
    response = make_client([0.1]).get("/health")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"


def test_content_security_policy_on_health():
    response = make_client([0.1]).get("/health")
    policy = response.headers["Content-Security-Policy"]
    assert "default-src 'self'" in policy
    assert "frame-ancestors 'none'" in policy


def test_unhandled_error_returns_request_id():
    client = make_client([0.1], raise_server_exceptions=False)
    app.app.state.collection = None  # makes /api/v1/journals raise AttributeError

    response = client.get("/health")  # sanity: unrelated route still fine
    assert response.status_code == 200

    response = client.get(
        "/api/v1/journals",
        params={"filter[q]": "x"},
        headers={"X-Request-ID": "boom1"},
    )
    assert response.status_code == 500
    assert response.json()["errors"][0]["meta"]["request_id"] == "boom1"


def test_startup_fails_clearly_when_collection_missing(tmp_path, monkeypatch):
    import importlib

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


# ---------- device selection ----------
def test_load_model_passes_the_resolved_device(monkeypatch):
    # The API embeds queries with the same model, so it must honour the same
    # setting. Loading it without `device=` would silently ignore EMBED_DEVICE.
    import sys
    from types import SimpleNamespace

    recorded = {}

    class RecordingTransformer:
        def __init__(self, name, device=None):
            recorded["name"] = name
            recorded["device"] = device

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        SimpleNamespace(SentenceTransformer=RecordingTransformer),
    )
    monkeypatch.setattr(app, "resolve_device", lambda requested: "cuda")

    target = SimpleNamespace(state=SimpleNamespace())
    app._load_model(target)

    assert recorded["device"] == "cuda"
    assert isinstance(target.state.model, RecordingTransformer)


def test_load_model_logs_the_model_window(monkeypatch, caplog):
    # The operator needs both numbers where the model is loaded: the window
    # `encode()` truncates at, and the encoder's positional budget.
    import sys
    from types import SimpleNamespace

    class WindowTransformer:
        def __init__(self, name, device=None):
            self.max_seq_length = 128

        class _AutoModel:
            class _Config:
                max_position_embeddings = 514

            config = _Config()

        auto_model = _AutoModel()

        def __getitem__(self, index):
            return self

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        SimpleNamespace(SentenceTransformer=WindowTransformer),
    )
    monkeypatch.setattr(app, "resolve_device", lambda requested: "cpu")

    target = SimpleNamespace(state=SimpleNamespace())
    with caplog.at_level("INFO"):
        app._load_model(target)

    record = next(
        r for r in caplog.records if r.getMessage() == "model ready"
    )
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


# ---------- JSON:API contract ----------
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


def test_journals_missing_identity_returns_500():
    r = make_client(
        [0.1], metadatas=[{"title": "Hanya judul"}],
        raise_server_exceptions=False,
    ).get("/api/v1/journals", params={"filter[q]": "x"})
    assert r.status_code == 500
    assert r.headers["content-type"].startswith("application/vnd.api+json")
    body = r.json()
    assert body["errors"][0]["code"] == "missing_identity"
    assert "data" not in body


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


def test_journals_415_on_parameterised_content_type():
    r = make_client([0.1]).get(
        "/api/v1/journals",
        params={"filter[q]": "x"},
        headers={"Content-Type": "application/vnd.api+json; charset=utf-8"},
    )
    assert r.status_code == 415
    assert r.headers["content-type"].startswith("application/vnd.api+json")
    assert r.json()["errors"][0]["status"] == "415"


def test_journals_406_on_unusable_accept():
    r = make_client([0.1]).get(
        "/api/v1/journals",
        params={"filter[q]": "x"},
        headers={"Accept": "text/html"},
    )
    assert r.status_code == 406
    assert r.json()["errors"][0]["status"] == "406"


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


def _resource_segment(self_link):
    """The single path segment after the collection prefix of a self link."""
    marker = "/api/v1/journals/"
    assert marker in self_link, self_link
    return self_link.split(marker, 1)[1]


def _journals_fixture_metadatas():
    return [
        {"title": f"Judul {i}", "oai_identifier": f"oai:eprints2.undip.ac.id:{i}"}
        for i in range(5)
    ]


def test_journals_collection_self_link_addresses_the_route():
    client = make_client([0.01 * i for i in range(5)], metadatas=_journals_fixture_metadatas())
    params = {"filter[q]": "x", "page[size]": 2}
    first = client.get("/api/v1/journals", params=params).json()

    links = first["links"]
    # The collection self link addresses the route, never the resource route.
    assert "/api/v1/journals/journals/" not in links["self"]
    assert links["self"].endswith("/api/v1/journals") or (
        "/api/v1/journals?" in links["self"]
    )
    assert "filter[q]" in links["self"]


def test_journals_collection_links_carry_first_last_prev_next_and_boundary_nulls():
    client = make_client([0.01 * i for i in range(5)], metadatas=_journals_fixture_metadatas())
    params = {"filter[q]": "x", "page[size]": 2}
    first = client.get("/api/v1/journals", params=params).json()
    last = client.get(
        "/api/v1/journals", params={**params, "page[number]": 3}
    ).json()

    links = first["links"]
    for key in ("first", "last", "prev", "next"):
        assert key in links
    assert links["prev"] is None
    assert links["next"] is not None
    assert last["links"]["next"] is None
    assert last["links"]["prev"] is not None


def test_journals_resource_self_links_carry_percent_encoded_id():
    client = make_client([0.01 * i for i in range(5)], metadatas=_journals_fixture_metadatas())
    params = {"filter[q]": "x", "page[size]": 2}
    first = client.get("/api/v1/journals", params=params).json()
    last = client.get(
        "/api/v1/journals", params={**params, "page[number]": 3}
    ).json()

    for page in (first, last):
        for resource in page["data"]:
            self_link = resource["links"]["self"]
            assert "journals/journals" not in self_link
            segment = _resource_segment(self_link)
            # The id is percent-encoded, so a URL id never splits the path.
            assert "/" not in segment
            assert unquote(segment) == resource["id"]


def test_journals_url_identity_is_raw_in_id_and_percent_encoded_in_self_link():
    # A URL identity (the identity chain's last resort) is the url's last path
    # segment with its extension stripped, so it stays raw in `id` and is
    # percent-encoded in the self link, keeping the resource addressable.
    url_metadata = [{"title": "Url", "url": "http://x/0.pdf"}]
    url_body = make_client([0.1], metadatas=url_metadata).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    ).json()
    url_resource = url_body["data"][0]
    url_segment = _resource_segment(url_resource["links"]["self"])
    assert url_resource["id"] == "0"
    assert "/" not in url_segment
    assert unquote(url_segment) == "0"


def test_journals_url_identity_uses_last_segment():
    metadatas = [
        {"title": "Trailing", "url": "https://eprints2.undip.ac.id/id/eprint/12345/"},
        {"title": "Pdf", "url": "http://what.ever.it.is/file.pdf"},
        {"title": "Deep", "url": "https://example.org/a/b/c"},
    ]
    body = make_client([0.1, 0.2, 0.3], metadatas=metadatas).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    ).json()
    assert [resource["id"] for resource in body["data"]] == ["12345", "file", "c"]


def test_journals_url_identity_without_path_is_a_500():
    r = make_client([0.1], metadatas=[{"title": "Bare", "url": "https://example.org"}]).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    )
    assert r.status_code == 500
    assert r.headers["content-type"] == "application/vnd.api+json"
    body = r.json()
    assert body["errors"][0]["code"] == "missing_identity"
    assert "data" not in body


def test_journals_url_identity_distinct_last_segments_are_distinct_ids():
    metadatas = [
        {"title": "One", "url": "https://example.org/a/first"},
        {"title": "Two", "url": "https://example.org/a/second"},
    ]
    body = make_client([0.1, 0.2], metadatas=metadatas).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    ).json()
    ids = [resource["id"] for resource in body["data"]]
    assert ids == ["first", "second"]
    assert len(set(ids)) == 2


# ---------- rate limiting ----------
def test_rate_limit_exceeded_returns_429_jsonapi_error():
    client = make_client([0.1])
    for _ in range(60):
        assert client.get("/api/v1/journals", params={"filter[q]": "x"}).status_code == 200
    r = client.get("/api/v1/journals", params={"filter[q]": "x"})
    assert r.status_code == 429
    assert r.headers["content-type"] == "application/vnd.api+json"
    assert r.json()["errors"][0]["code"] == "rate_limited"
    assert int(r.headers["retry-after"]) >= 1


def test_rate_limit_can_be_disabled(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "0")
    import importlib
    from common import config as settings
    try:
        importlib.reload(settings)
        reloaded = importlib.reload(app)
        reloaded.app.state.model = FakeModel()
        reloaded.app.state.collection = FakeCollection([0.1])
        reloaded.app.state.summarize = lambda q, r: "Ringkasan [1]"
        client = TestClient(reloaded.app)
        for _ in range(70):
            assert client.get("/api/v1/journals", params={"filter[q]": "x"}).status_code == 200
    finally:
        monkeypatch.delenv("RATE_LIMIT_PER_MINUTE", raising=False)
        importlib.reload(settings)
        importlib.reload(app)


def test_health_not_rate_limited(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "1")
    import importlib
    from common import config as settings
    try:
        importlib.reload(settings)
        reloaded = importlib.reload(app)
        client = TestClient(reloaded.app)
        for _ in range(5):
            assert client.get("/health").status_code == 200
    finally:
        monkeypatch.delenv("RATE_LIMIT_PER_MINUTE", raising=False)
        importlib.reload(settings)
        importlib.reload(app)


def test_llm_rate_limit_returns_list_only_without_calling_llm(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_LLM_PER_MINUTE", "1")
    import importlib
    from common import config as settings
    calls = []

    def spy(q, r):
        calls.append(q)
        return "Ringkasan [1]"

    try:
        importlib.reload(settings)
        reloaded = importlib.reload(app)
        reloaded.app.state.model = FakeModel()
        reloaded.app.state.collection = FakeCollection([0.1])
        reloaded.app.state.summarize = spy
        client = TestClient(reloaded.app)
        first = client.get("/api/v1/journals", params={"filter[q]": "x"})
        second = client.get("/api/v1/journals", params={"filter[q]": "x"})
        assert first.status_code == 200 and first.json()["meta"]["status"] == "full"
        assert second.status_code == 200
        assert second.json()["meta"]["status"] == "list_only"
        assert "batas" in second.json()["meta"]["summary_error"].lower()
        assert len(calls) == 1
    finally:
        monkeypatch.delenv("RATE_LIMIT_LLM_PER_MINUTE", raising=False)
        importlib.reload(settings)
        importlib.reload(app)


def test_rate_limiter_drops_expired_key_entry():
    limiter = SlidingWindowLimiter(1, window=60.0, max_keys=10)
    allowed, _ = limiter.check("ip-a", now=100.0)
    assert allowed
    # Window elapsed; a fresh check is allowed and key must not linger.
    allowed, _ = limiter.check("ip-a", now=200.0)
    assert allowed
    assert len(limiter._hits) == 1


def test_rate_limiter_caps_tracked_keys():
    limiter = SlidingWindowLimiter(1, window=60.0, max_keys=3)
    for i in range(20):
        allowed, _ = limiter.check(f"ip-{i}", now=100.0 + i)
        assert allowed
        assert len(limiter._hits) <= 3


def test_requests_below_limit_are_unaffected():
    client = make_client([0.1])
    for _ in range(5):
        assert client.get("/api/v1/journals", params={"filter[q]": "x"}).status_code == 200
