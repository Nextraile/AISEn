"""Stage 2 streaming tests: fsync, idempotence, manifest, limited runs, window."""

import hashlib
import json
import sys
import types

import pytest

from ingestion.filter import version
from ingestion.normalize import stage as normalize_stage
from ingestion.normalize.stage import normalize
from ingestion.support import durable, paths


# ---------- helpers ---------------------------------------------------------
def harvested_line(
    *, identifier="oai:1", title="Judul", description="", creators=None,
    date=None, urls=None, relations=None, receipt_index=0, datestamp="2026-11-28",
    dc_type=None, dc_subject=None, dc_language=None, dc_publisher=None, sets=None,
):
    """One `harvested.jsonl` line, the shape stage 1 writes."""
    dc = {
        "title": [title] if title is not None else [],
        "creator": list(creators or []),
        "description": [description] if description is not None else [],
        "date": [date] if date is not None else [],
        "identifier": list(urls if urls is not None else ["https://example.org/1.pdf"]),
        "relation": list(relations or []),
        "type": list(dc_type or []),
        "subject": list(dc_subject or []),
        "language": list(dc_language or []),
        "publisher": list(dc_publisher or []),
    }
    return {
        "oai_identifier": identifier,
        "oai_datestamp": datestamp,
        "deleted": False,
        "sets": list(sets or []),
        "receipt_index": receipt_index,
        "page_sha256": "",
        "dc_sha256": "",
        "dc": dc,
    }


def write_harvested(temp_dir, records):
    path = paths.pipeline_paths(temp_dir).harvested
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )
    return path


def run_normalize(temp_dir, **kwargs):
    harvested = paths.pipeline_paths(temp_dir).harvested
    return normalize(harvested, temp_dir=temp_dir, **kwargs)


def read_normalized(temp_dir):
    path = paths.pipeline_paths(temp_dir).normalized
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ---------- the fixed-point loop --------------------------------------------
def test_normalize_fsyncs_the_directory_after_renaming(tmp_path, monkeypatch):
    # The rename is made durable by fsyncing the parent directory.
    seen = []
    monkeypatch.setattr(
        durable, "_fsync_directory", lambda directory: seen.append(directory)
    )
    write_harvested(tmp_path, [harvested_line()])

    run_normalize(tmp_path)

    out = paths.pipeline_paths(tmp_path)
    assert out.normalized.parent in seen


# ---------- embedding window -------------------------------------------------
def test_embedding_window_follows_the_model_and_is_read_once(monkeypatch):
    # The window is read from the model, not hardcoded, and cached: the loader
    # must run once however many strips ask for it.
    calls = []
    monkeypatch.setattr(normalize_stage, "_WINDOW_TOKENS", None)
    monkeypatch.setattr(
        normalize_stage, "_load_window_tokens", lambda: calls.append(1) or 128
    )
    assert normalize_stage._embedding_window_tokens() == 128
    assert normalize_stage._embedding_window_tokens() == 128
    assert len(calls) == 1


def test_load_window_tokens_delegates_to_model_windows(monkeypatch):
    # `_load_window_tokens` reads the effective window through `model_windows`
    # rather than touching `max_seq_length` itself. The model is stubbed at the
    # `sentence_transformers` seam so the test runs without torch.
    class StubTransformer:
        def __init__(self, name, device=None):
            self.max_seq_length = 128

    monkeypatch.setattr(normalize_stage, "_WINDOW_TOKENS", None)
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=StubTransformer),
    )

    assert normalize_stage._load_window_tokens() == 128


def test_embedding_window_refuses_a_value_that_is_not_a_positive_int(monkeypatch):
    # A missing or nonsensical `max_seq_length` must fail loudly, not silently
    # place every stripped span outside an unknown window.
    monkeypatch.setattr(normalize_stage, "_WINDOW_TOKENS", None)
    monkeypatch.setattr(normalize_stage, "_load_window_tokens", lambda: None)
    with pytest.raises(RuntimeError, match="max_seq_length"):
        normalize_stage._embedding_window_tokens()


# ---------- stage invariants ------------------------------------------------
def test_running_normalize_twice_is_byte_identical(tmp_path):
    write_harvested(
        tmp_path,
        [
            harvested_line(identifier="oai:1", description="Fish &amp;lt; Chips"),
            harvested_line(identifier="oai:2", description="Kata kunci: air\nlanjut"),
        ],
    )
    normalized = paths.pipeline_paths(tmp_path).normalized
    manifest = paths.pipeline_paths(tmp_path).normalize_manifest

    run_normalize(tmp_path)
    first_normalized = normalized.read_bytes()
    first_manifest = manifest.read_bytes()

    run_normalize(tmp_path)

    assert normalized.read_bytes() == first_normalized
    assert manifest.read_bytes() == first_manifest


def test_manifest_has_no_timestamp_and_counts_the_lines(tmp_path):
    write_harvested(
        tmp_path,
        [harvested_line(identifier=f"oai:{i}") for i in range(5)],
    )
    stats = run_normalize(tmp_path)

    manifest = json.loads(
        paths.pipeline_paths(tmp_path).normalize_manifest.read_text(encoding="utf-8")
    )
    lines = paths.pipeline_paths(tmp_path).normalized.read_text(
        encoding="utf-8"
    ).splitlines()

    assert set(manifest) == {"input_sha256", "record_count", "filter_version"}
    assert manifest["record_count"] == len(lines) == stats["records"] == stats["lines_in"]
    harvested = paths.pipeline_paths(tmp_path).harvested
    assert manifest["input_sha256"] == hashlib.sha256(harvested.read_bytes()).hexdigest()
    assert manifest["filter_version"] == version.filter_version()


def test_limited_normalize_removes_a_full_runs_manifest(tmp_path):
    write_harvested(
        tmp_path, [harvested_line(identifier=f"oai:{i}") for i in range(4)]
    )
    manifest = paths.pipeline_paths(tmp_path).normalize_manifest

    run_normalize(tmp_path)
    assert manifest.exists()
    assert json.loads(manifest.read_text(encoding="utf-8"))["record_count"] == 4

    run_normalize(tmp_path, limit=2)

    # The truncated file must not sit beside the manifest of the full run: it
    # still validates (it describes an unchanged harvest) and would let stage 3
    # accept a corpus this file no longer holds.
    assert not manifest.exists()
