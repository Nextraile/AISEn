"""The raw-dump seed: `.opencode/raw/records.jsonl` -> `harvested.jsonl`.

The seed is a migration, not a stage, so these tests assert the three contracts
that matter: the documented `python -m` command works, the dump maps onto the
stage-1 artifact key for key, and the result is a file stage 2 can read without
a `KeyError`. Every dump here is written to `tmp_path`; the real 156 MB file is
never touched.
"""

import json
import os
import pathlib
import subprocess
import sys

import pytest

from ingestion.harvest import records as harvest_module
from ingestion import seed_from_export
from ingestion.support import durable, paths

# `ingestion.cli.main` is deliberately not imported. It used to be, purely so
# `journal._write` could find `_atomic_write`, and that side effect hid the bug
# `test_documented_command_*` now guards: the real command failed while every
# in-process test passed. The subprocess tests run the command as an operator
# does; the direct `seed` calls below no longer touch that lookup at all.

RECORD_FIELDS = {
    "oai_identifier", "oai_datestamp", "deleted", "sets", "receipt_index",
    "page_sha256", "dc_sha256", "dc",
}
DC_FIELDS = set(harvest_module.DC_FIELDS)

def write_dump(tmp_path, entries, name="records.jsonl"):
    path = tmp_path / name
    path.write_text(
        "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries),
        encoding="utf-8",
    )
    return path

def dump_entry(identifier, datestamp, sets=None, deleted=False, **metadata):
    return {
        "identifier": identifier,
        "datestamp": datestamp,
        "set_spec": sets or [],
        "deleted": deleted,
        "metadata": metadata,
    }

def seed_into(tmp_path, entries, **kwargs):
    """Seed a small dump into `tmp_path/temp`, as production does."""
    dump = write_dump(tmp_path, entries)
    temp = tmp_path / "temp"
    stats = seed_from_export.seed(dump, temp_dir=temp, **kwargs)
    return dump, temp, stats

def read_harvested(temp):
    harvested = paths.pipeline_paths(temp).harvested
    return [
        json.loads(line)
        for line in harvested.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

def read_state(temp):
    return json.loads(
        paths.harvest_paths(temp)["state"].read_text(encoding="utf-8")
    )

# ---------- the documented command ------------------------------------------
def run_seed(tmp_path, *args):
    """`python -m ingestion.seed_from_export` in its own process.

    The in-process tests cannot catch a defect in this command: `-m` registers
    the seed as `__main__` and no `ingestion.cli.main` module exists, which is
    exactly the state that raised `AttributeError: module '__main__' has no
    attribute '_atomic_write'`. Only a real `-m` run reproduces it.
    """
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env["PYTHONPATH"] = str(pathlib.Path(__file__).resolve().parent.parent)
    return subprocess.run(
        [sys.executable, "-m", "ingestion.seed_from_export", *args],
        cwd=str(pathlib.Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
    )

def test_documented_command_seeds_a_dump_as_a_subprocess(tmp_path):
    """The command in the module docstring exits 0 and writes both artifacts."""
    dump = write_dump(tmp_path, [
        dump_entry("oai:test:first", "2020-01-07T01:33:19Z", title=["Satu"]),
        dump_entry("oai:test:gone", "2020-01-08", deleted=True),
        dump_entry("oai:test:last", "2021-05-02T10:00:00Z", title=["Tiga"]),
    ])
    temp = tmp_path / "temp"
    result = run_seed(tmp_path, str(dump), "--fresh", "--temp-dir", str(temp))
    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr

    harvested = paths.pipeline_paths(temp).harvested
    records = [
        json.loads(line)
        for line in harvested.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [record["oai_identifier"] for record in records] == [
        "oai:test:first", "oai:test:gone", "oai:test:last",
    ]
    assert [record["receipt_index"] for record in records] == [0, 1, 2]
    assert records[1]["deleted"] is True and records[1]["dc"] == {}
    assert set(records[0]) == RECORD_FIELDS
    # The watermark is written, and through `_atomic_write`, not `_write`.
    assert read_state(temp)["from"] == "2021-05-02T09:59:59Z"
    assert "stage complete" in result.stderr

def test_documented_command_refuses_to_overwrite(tmp_path):
    """The refusal is the same contract in-process and under `-m`."""
    dump = write_dump(tmp_path, [dump_entry("oai:test:1", "2020-01-07")])
    temp = tmp_path / "temp"
    first = run_seed(tmp_path, str(dump), "--fresh", "--temp-dir", str(temp))
    assert first.returncode == 0, first.stderr
    before = paths.pipeline_paths(temp).harvested.read_text(encoding="utf-8")

    second = run_seed(tmp_path, str(dump), "--temp-dir", str(temp))
    assert second.returncode != 0
    assert "FileExistsError" in second.stderr
    assert paths.pipeline_paths(temp).harvested.read_text(encoding="utf-8") == before

# ---------- key mapping -----------------------------------------------------
def test_dump_keys_map_to_artifact_keys(tmp_path):
    _, temp, _ = seed_into(tmp_path, [dump_entry(
        "oai:test:1", "2020-01-07T01:33:19Z", sets=["eprints"],
        title=["Judul"], creator=["Penulis"], description=["Abstrak " + "x" * 60],
    )])
    record = read_harvested(temp)[0]
    assert record["oai_identifier"] == "oai:test:1"
    assert record["oai_datestamp"] == "2020-01-07T01:33:19Z"
    assert record["sets"] == ["eprints"]
    assert record["deleted"] is False
    assert record["dc"]["title"] == ["Judul"]
    assert record["dc"]["creator"] == ["Penulis"]

def test_dump_key_is_not_carried_over(tmp_path):
    """The artifact uses stage-1 names, not the dump's (`identifier`, `metadata`)."""
    _, temp, _ = seed_into(tmp_path, [dump_entry("oai:test:1", "2020-01-07")])
    record = read_harvested(temp)[0]
    assert "identifier" not in record
    assert "metadata" not in record
    assert "datestamp" not in record
    assert "set_spec" not in record

def test_metadata_elements_outside_oai_dc_are_dropped(tmp_path):
    """`doi` is real in the dump; it is not a Dublin Core element, so it goes."""
    _, temp, _ = seed_into(tmp_path, [dump_entry(
        "oai:test:1", "2020-01-07", title=["Judul"], doi=["10.1/x"],
    )])
    assert read_harvested(temp)[0]["dc"]["title"] == ["Judul"]
    assert "doi" not in read_harvested(temp)[0]["dc"]

# ---------- tombstones and order --------------------------------------------
def test_tombstones_and_file_order_are_preserved(tmp_path):
    _, temp, _ = seed_into(tmp_path, [
        dump_entry("oai:test:first", "2020-01-07", title=["Satu"]),
        dump_entry("oai:test:gone", "2020-01-08", deleted=True),
        dump_entry("oai:test:last", "2020-01-09", title=["Tiga"]),
    ])
    records = read_harvested(temp)
    assert [r["oai_identifier"] for r in records] == [
        "oai:test:first", "oai:test:gone", "oai:test:last",
    ]
    assert [r["deleted"] for r in records] == [False, True, False]
    assert records[1]["dc"] == {}

# ---------- receipt_index and page_sha256 -----------------------------------
def test_receipt_index_is_zero_based_in_dump_order(tmp_path):
    _, temp, _ = seed_into(tmp_path, [
        dump_entry(f"oai:test:{i}", "2020-01-07") for i in range(5)
    ])
    assert [r["receipt_index"] for r in read_harvested(temp)] == [0, 1, 2, 3, 4]

def test_receipt_index_ignores_blank_lines(tmp_path):
    """The counter numbers records, so a trailing blank line cannot shift it."""
    dump = write_dump(tmp_path, [dump_entry("oai:test:a", "2020-01-07")])
    with dump.open("a", encoding="utf-8") as handle:
        handle.write("\n")
    temp = tmp_path / "temp"
    seed_from_export.seed(dump, temp_dir=temp)
    assert [r["receipt_index"] for r in read_harvested(temp)] == [0]

def test_page_sha256_is_empty(tmp_path):
    """The dump kept no page boundary, so there is no page identity."""
    _, temp, _ = seed_into(tmp_path, [
        dump_entry("oai:test:1", "2020-01-07", title=["Judul"]),
        dump_entry("oai:test:2", "2020-01-08", deleted=True),
    ])
    assert [r["page_sha256"] for r in read_harvested(temp)] == ["", ""]

# ---------- overwrite refusal -----------------------------------------------
def test_refuses_overwrite_without_fresh(tmp_path):
    dump, temp, _ = seed_into(tmp_path, [dump_entry("oai:test:1", "2020-01-07")])
    before = (temp / "harvested.jsonl").read_text(encoding="utf-8")
    with pytest.raises(FileExistsError):
        seed_from_export.seed(dump, temp_dir=temp)
    assert (temp / "harvested.jsonl").read_text(encoding="utf-8") == before

def test_fresh_replaces_artifact_and_watermark(tmp_path):
    _, temp, _ = seed_into(tmp_path, [dump_entry("oai:test:old", "2020-01-07T01:33:19Z")])
    assert read_harvested(temp)[0]["oai_identifier"] == "oai:test:old"
    dump = write_dump(tmp_path, [dump_entry("oai:test:new", "2021-06-01T00:00:00Z")])
    seed_from_export.seed(dump, fresh=True, temp_dir=temp)
    assert [r["oai_identifier"] for r in read_harvested(temp)] == ["oai:test:new"]
    assert read_state(temp)["from"] == "2021-05-31T23:59:59Z"

# ---------- streaming write --------------------------------------------------
def test_artifact_is_renamed_into_place_not_written_as_one_string(
    tmp_path, monkeypatch,
):
    """The artifact is staged in a sibling file, fsynced, then renamed.

    The real dump produced a 166 MiB artifact for a 156 MiB input, and buffering
    it made the peak RSS a multiple of the output. The `_atomic_write` refusal
    below fails on any attempt to persist the artifact from one joined string.
    """
    from ingestion.support import durable

    calls: list[tuple] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def spy_fsync(fd):
        calls.append(("fsync", fd))
        return real_fsync(fd)

    def spy_replace(src, dst):
        calls.append(("replace", str(src), str(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    monkeypatch.setattr(os, "replace", spy_replace)
    monkeypatch.setattr(
        durable, "_fsync_directory", lambda directory: calls.append(("dir_fsync", str(directory)))
    )
    real_atomic_write = durable._atomic_write

    def refuse_artifact_write(path, text):
        if pathlib.Path(path).name == "harvested.jsonl":
            pytest.fail(
                f"the artifact was persisted as one string via _atomic_write({path})"
            )
        return real_atomic_write(path, text)

    monkeypatch.setattr(durable, "_atomic_write", refuse_artifact_write)

    _, temp, _ = seed_into(tmp_path, [
        dump_entry(f"oai:test:{i}", "2020-01-07", title=[f"Judul {i}"])
        for i in range(3)
    ])
    harvested = paths.pipeline_paths(temp).harvested
    assert [record["receipt_index"] for record in read_harvested(temp)] == [0, 1, 2]
    stages = [call[0] for call in calls]
    # The artifact's rename is the first one; the watermark write renames after.
    replaces = [call for call in calls if call[0] == "replace"]
    _, src, dst = replaces[0]
    assert stages.index("fsync") < stages.index("replace")
    # Renamed from the sibling temp file, so the replace stays on one filesystem.
    assert src == str(harvested.with_name(harvested.name + ".tmp"))
    assert dst == str(harvested)
    assert "dir_fsync" in stages[stages.index("replace"):]
    assert not harvested.with_name(harvested.name + ".tmp").exists()

def test_failed_conversion_leaves_no_artifact_or_temp_file(tmp_path):
    """A dump that fails mid-stream leaves nothing to be read as a corpus."""
    dump = write_dump(tmp_path, [dump_entry("oai:test:1", "2020-01-07")])
    with dump.open("a", encoding="utf-8") as handle:
        handle.write('{"identifier": "oai:test:2", "metadata": []}\n')
    temp = tmp_path / "temp"
    with pytest.raises(ValueError):
        seed_from_export.seed(dump, fresh=True, temp_dir=temp)
    harvested = paths.pipeline_paths(temp).harvested
    assert not harvested.exists()
    assert not harvested.with_name(harvested.name + ".tmp").exists()

# ---------- stage 2 input contract ------------------------------------------
def test_output_satisfies_stage_2_input_contract(tmp_path):
    """Every record has all eight artifact keys and all fifteen `dc` fields.

    Stage 2 reads `oai_identifier`, `oai_datestamp`, `deleted`, `receipt_index`
    and every `dc` element directly, so a missing key there is a `KeyError`, not
    a default. Tombstones are included because `dc: {}` is the easy case to get
    wrong.
    """
    _, temp, _ = seed_into(tmp_path, [
        dump_entry("oai:test:live", "2020-01-07", title=["Judul"]),
        dump_entry("oai:test:gone", "2020-01-08", deleted=True),
    ])
    records = read_harvested(temp)
    assert len(records) == 2
    for record in records:
        assert set(record) == RECORD_FIELDS
        assert isinstance(record["receipt_index"], int)
        assert isinstance(record["sets"], list)
        assert isinstance(record["dc_sha256"], str)
        if record["deleted"]:
            assert record["dc"] == {}
            continue
        assert set(record["dc"]) == DC_FIELDS
        for field in harvest_module.DC_FIELDS:
            assert isinstance(record["dc"][field], list)

def test_absent_dc_elements_are_empty_lists(tmp_path):
    _, temp, _ = seed_into(tmp_path, [dump_entry(
        "oai:test:1", "2020-01-07", title=["Judul"],
    )])
    dc = read_harvested(temp)[0]["dc"]
    assert dc["title"] == ["Judul"]
    for field in DC_FIELDS - {"title"}:
        assert dc[field] == []

# ---------- watermark -------------------------------------------------------
def test_watermark_is_written_with_expected_from(tmp_path):
    """`from` is the newest datestamp minus one granularity unit."""
    _, temp, _ = seed_into(tmp_path, [
        dump_entry("oai:test:old", "2020-01-07T01:33:19Z"),
        dump_entry("oai:test:new", "2021-05-02T10:00:00Z"),
        dump_entry("oai:test:mid", "2020-06-01T00:00:00Z"),
    ])
    state = read_state(temp)
    assert state["schema"] == "harvested-v1"
    assert state["from"] == "2021-05-02T09:59:59Z"
    assert state["from_granularity"] == "YYYY-MM-DDThh:mm:ssZ"

def test_watermark_schema_is_stage_1_schema(tmp_path):
    """Stage 1 and the sync refuse a state whose schema is not `harvested-v1`."""
    _, temp, _ = seed_into(tmp_path, [dump_entry("oai:test:1", "2020-01-07")])
    assert read_state(temp)["schema"] == harvest_module.STATE_SCHEMA

# ---------- accounting ------------------------------------------------------
def test_stage_line_accounts_for_every_record(tmp_path, caplog):
    entries = [dump_entry(f"oai:test:{i}", "2020-01-07T01:33:19Z") for i in range(3)]
    with caplog.at_level("INFO", logger="aisen.ingest"):
        _, _, stats = seed_into(tmp_path, entries)
    assert stats["scanned"] == stats["kept"] + stats["dropped_total"]
    assert stats["scanned"] == 3
    assert stats["kept"] == 3
    assert stats["dropped_total"] == 0
    assert any(
        getattr(record, "event", "") == "stage_completed"
        or "stage complete" in record.getMessage()
        for record in caplog.records
    )

# ---------- what the seed does not prove ------------------------------------
# The seed deliberately does not exercise `U+FFFE`. It converts already-parsed
# JSON, so stage 1's repair (`_strip_illegal_xml_chars`), `sickle` and
# `_page_cursor` never run here. A seeded run proves stages 2-4 and nothing
# about stage 1; the repair stays unproven until a live harvest is compared
# against `.opencode/raw/repairs.jsonl`.
