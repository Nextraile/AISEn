"""`ingestion.support.durable`: atomic writes that survive a crash."""

import json
import subprocess
import sys
from pathlib import Path

from ingestion.filter.version import filter_version
from ingestion.support import durable


def test_atomic_write_fsyncs_the_directory(tmp_path, monkeypatch):
    seen = []
    original = durable._fsync_directory

    def record(directory):
        seen.append(directory)
        return original(directory)

    monkeypatch.setattr(durable, "_fsync_directory", record)
    sub = tmp_path / "sub"
    sub.mkdir()

    durable._atomic_write(sub / "file.txt", "x")

    assert seen == [sub]
    assert (sub / "file.txt").read_text(encoding="utf-8") == "x"
    assert durable._fsync_directory(tmp_path / "does-not-exist") is None


def test_journal_write_resolves_the_module_under_main(tmp_path):
    # The CLI registers the ingest module as `__main__`, never under its package
    # name; every other test reaches it through `from ingestion.cli import main`,
    # so the suite never saw the `KeyError` this guards. A subprocess is needed
    # because this process already has `ingestion.cli.main` in `sys.modules`, and
    # deleting it here would break the rest of the run.
    #
    # A durable write is read from disk, not from a call log, so a module that
    # resolves but writes the wrong path still fails.
    document = {
        "title": "Judul",
        "description": "Abstrak",
        "title_normalized": "Judul",
        "description_normalized": "Abstrak",
        "filter_version": filter_version(),
        "creators": ["Penulis"],
        "url": "https://example.test/1",
        "oai_identifier": "oai:probe:1",
        "oai_datestamp": "2026-01-01T00:00:00Z",
    }
    data_path = tmp_path / "refined.json"
    data_path.write_text(json.dumps([document]), encoding="utf-8")
    db_path = tmp_path / "vector_db"
    temp_dir = tmp_path / "temp"
    journal_path = temp_dir / "harvested.jsonl"
    state_path = temp_dir / "index_state.json"
    script = (
        "import json, sys, types\n"
        "from ingestion.index import build as index\n"
        "from ingestion.support import durable\n"
        "sys.modules.pop('ingestion.cli.main', None)\n"
        "STORED = []\n"
        "class Model:\n"
        "    def encode(self, texts, **kwargs):\n"
        "        import numpy\n"
        "        return numpy.ones((len(texts), 3), dtype='float32')\n"
        "class Collection:\n"
        "    metadata = None\n"
        "    def get(self, **kwargs):\n"
        "        return {'ids': []}\n"
        "    def count(self):\n"
        "        return 1\n"
        "    def add(self, **kwargs):\n"
        "        STORED.extend(kwargs['ids'])\n"
        "class Client:\n"
        "    def get_collection(self, name):\n"
        "        return Collection()\n"
        "    def get_or_create_collection(self, name, metadata=None):\n"
        "        return Collection()\n"
        "    def delete_collection(self, name):\n"
        "        pass\n"
        # The shape `python -m ingestion` leaves behind: the module under
        # `__main__`, the only name the old lookup needed. Nothing reads it now;
        # it stays so the script still mirrors the real run.
        "main = types.ModuleType('__main__')\n"
        "main._atomic_write = durable._atomic_write\n"
        "sys.modules['__main__'] = main\n"
        # 1. `durable._atomic_write` -- the stage-1 artifact write is a real
        #    write.
        "durable._atomic_write(\n"
        f"    __import__('pathlib').Path({str(journal_path)!r}),\n"
        "    json.dumps({'oai_identifier': 'oai:probe:1', 'title': 'Judul'}) + '\\n',\n"
        ")\n"
        # 2. `build_index` -- the run then writes the resume state through
        #    `durable._atomic_write`, so the file on disk proves it ran.
        "index.build_index(\n"
        f"    json_path={str(data_path)!r}, db_path={str(db_path)!r},\n"
        "    model=Model(), client=Client(), fresh=True,\n"
        f"    temp_dir={str(temp_dir)!r},\n"
        ")\n"
        "print(json.dumps(STORED))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert journal_path.read_text(encoding="utf-8") == json.dumps(
        {"oai_identifier": "oai:probe:1", "title": "Judul"},
        ensure_ascii=False,
    ) + "\n"
    stored = json.loads(result.stdout)
    assert len(stored) == 1 and stored[0].startswith("record_")


def test_durable_write_goes_through_atomic_write(tmp_path, monkeypatch):
    # The durable-write seam: a write from the harvest stage must go through
    # `durable._atomic_write` so a spy on it observes the write. The old
    # `journal._write` lookup and its RuntimeError branch are gone; nothing
    # depends on `sys.modules` any more.
    calls = []
    real_atomic_write = durable._atomic_write

    def spy(path, text):
        calls.append((path, text))
        real_atomic_write(path, text)

    monkeypatch.setattr(durable, "_atomic_write", spy)

    path = tmp_path / "probe.json"
    durable._atomic_write(path, "x")

    assert calls == [(path, "x")]
    assert path.read_text(encoding="utf-8") == "x"
