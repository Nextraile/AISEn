"""Tests for `ingestion.index.state`: resume state and the collection lookups."""

import json

import pytest

from ingestion.index import build, state
from ingestion.support import settings as ingestion_settings
from tests.support.index_fakes import (
    CountingClient,
    CountingModel,
    FakeModel,
    _write_json,
)


def test_index_crash_leaves_a_resumable_partial_collection(tmp_path):
    json_path = _write_json(tmp_path, n=4)
    temp = tmp_path / "temp"

    # First run dies after storing 2 of the 4 rows.
    first = CountingClient(fail_after=2)
    with pytest.raises(KeyboardInterrupt):
        build.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=first,
            batch_size=2,
            temp_dir=temp, backup=False
    )
    assert first.deleted == ingestion_settings.SETTINGS.collection_name
    assert first.collection.count() == 2


def test_index_resume_after_an_insert_kill_reuses_the_complete_cache(tmp_path):
    # A kill during inserting leaves a *finished* encode cache behind. The
    # resume must use it: re-encoding 48k abstracts because the insert was
    # interrupted would be the most expensive possible way to recover.
    json_path = _write_json(tmp_path, n=4)
    temp = tmp_path / "temp"

    with pytest.raises(KeyboardInterrupt):
        build.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=CountingClient(fail_after=2),
            embed_chunk_size=2,
            temp_dir=temp, backup=False
    )
    state = json.loads((temp / "index_state.json").read_text(encoding="utf-8"))
    assert state["phase"] == "building"
    assert (temp / "index_vectors.npy").exists()

    model = CountingModel()
    build.build_index(
        json_path=json_path,
        model=model,
        client=CountingClient(),
        embed_chunk_size=2,
        temp_dir=temp, backup=False
    )

    # Nothing was encoded again; the whole cache was reused.
    assert model.calls == []


def test_corrupt_index_state_is_reported_and_ignored(tmp_path, caplog):
    # A missing state file is the normal first build; a corrupt one used to look
    # identical and silently fall into _resumable_stored_ids, which deletes the
    # collection. It still returns None, but now it says so.
    state_file = tmp_path / "index_state.json"
    state_file.write_text("{", encoding="utf-8")

    with caplog.at_level("WARNING"):
        assert state._load_index_state(state_file) is None

    warnings = [
        r for r in caplog.records if r.getMessage() == "index resume state unreadable"
    ]
    assert len(warnings) == 1
    assert warnings[0].extra_data["path"] == state_file

    caplog.clear()
    with caplog.at_level("WARNING"):
        assert state._load_index_state(tmp_path / "absent.json") is None
    assert caplog.records == []


def test_index_resume_refused_when_the_dtype_changed(tmp_path, ingest_settings):
    # A half-built collection whose vectors came from another dtype is not a
    # smaller version of this build: continuing would mix two precisions in one
    # index, so the collection is deleted and rebuilt.
    json_path = _write_json(tmp_path, n=4)
    temp = tmp_path / "temp"

    with pytest.raises(KeyboardInterrupt):
        build.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=CountingClient(fail_after=2),
            batch_size=2,
            temp_dir=temp, backup=False
        )

    ingest_settings(embed_dtype="float16")
    client = CountingClient()
    build.build_index(
        json_path=json_path,
        model=FakeModel(),
        client=client,
        temp_dir=temp, backup=False
    )

    assert client.deleted == ingestion_settings.SETTINGS.collection_name


def test_index_resume_refused_when_the_window_changed(tmp_path, ingest_settings):
    # The same corpus embedded at another truncation is a different corpus, and
    # `corpus_hash` does not move with the window.
    json_path = _write_json(tmp_path, n=4)
    temp = tmp_path / "temp"

    with pytest.raises(KeyboardInterrupt):
        build.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=CountingClient(fail_after=2),
            batch_size=2,
            temp_dir=temp, backup=False
        )

    ingest_settings(embed_max_seq_length=512)
    client = CountingClient()
    build.build_index(
        json_path=json_path,
        model=FakeModel(),
        client=client,
        temp_dir=temp, backup=False
    )

    assert client.deleted == ingestion_settings.SETTINGS.collection_name


def test_resumable_stored_ids_records_window_but_never_a_dtype():
    # The resume path has no model loaded, so it cannot know the concrete
    # dtype; it writes the window and leaves `embed_dtype` absent rather than
    # recording a guessed one.
    client = CountingClient()
    previous = {
        "phase": "building",
        "fingerprint": "fp",
        "model": ingestion_settings.SETTINGS.model_name,
        "embed_dtype": "auto",
        "max_seq_length": 0,
        "target": 2,
    }

    stored = state._resumable_stored_ids(
        client,
        fingerprint="fp",
        state=previous,
        fresh=False,
        model_name=ingestion_settings.SETTINGS.model_name,
        embed_dtype="auto",
        embed_max_seq_length=0,
    )

    assert stored == set()
    assert client.deleted is None
    assert client.created_metadata["embed_max_seq_length"] == 0
    assert "embed_dtype" not in client.created_metadata
    assert "embed_dtype" not in client.collection.metadata


def test_resumable_stored_ids_refuses_a_changed_dtype():
    # The guard itself, without a build around it: same corpus and model, other
    # dtype, so the stored rows may not be reused.
    client = CountingClient()
    previous = {
        "phase": "building",
        "fingerprint": "fp",
        "model": ingestion_settings.SETTINGS.model_name,
        "embed_dtype": "auto",
        "max_seq_length": 0,
        "target": 2,
    }

    stored = state._resumable_stored_ids(
        client,
        fingerprint="fp",
        state=previous,
        fresh=False,
        model_name=ingestion_settings.SETTINGS.model_name,
        embed_dtype="float16",
        embed_max_seq_length=0,
    )

    assert stored == set()
    assert client.deleted == ingestion_settings.SETTINGS.collection_name


def test_resumable_stored_ids_refuses_a_changed_window():
    client = CountingClient()
    previous = {
        "phase": "building",
        "fingerprint": "fp",
        "model": ingestion_settings.SETTINGS.model_name,
        "embed_dtype": "auto",
        "max_seq_length": 0,
        "target": 2,
    }

    stored = state._resumable_stored_ids(
        client,
        fingerprint="fp",
        state=previous,
        fresh=False,
        model_name=ingestion_settings.SETTINGS.model_name,
        embed_dtype="auto",
        embed_max_seq_length=512,
    )

    assert stored == set()
    assert client.deleted == ingestion_settings.SETTINGS.collection_name


def test_resumable_stored_ids_resumes_when_dtype_and_window_match():
    # The other half of the guard: identical settings must still resume, or the
    # refusal tests above would pass on a function that always refuses.
    client = CountingClient()
    client.collection.records["record_a"] = {
        "embedding": [1.0, 0.0],
        "metadata": {"record_hash": "h"},
        "document": "d",
    }
    previous = {
        "phase": "building",
        "fingerprint": "fp",
        "model": ingestion_settings.SETTINGS.model_name,
        "embed_dtype": "auto",
        "max_seq_length": 0,
        "target": 2,
    }

    stored = state._resumable_stored_ids(
        client,
        fingerprint="fp",
        state=previous,
        fresh=False,
        model_name=ingestion_settings.SETTINGS.model_name,
        embed_dtype="auto",
        embed_max_seq_length=0,
    )

    assert stored == {"record_a"}
    assert client.deleted is None
