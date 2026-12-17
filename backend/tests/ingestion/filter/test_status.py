"""The CLI `--status` prints per-stage counts."""

import json

from ingestion.cli import main as ingest
from tests.support.filter_fixtures import (
    normalized_record,
    run_filter,
    write_normalized,
)


def test_cli_status_prints_per_stage_counts(tmp_path, ingest_settings, capsys):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1, abstract_state="absent"),
        ],
    )
    run_filter(tmp_path)

    assert ingest.main(["--status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["filter"]["scanned"] == 2
    assert status["filter"]["kept"] == 1
    assert status["filter"]["dropped_total"] == 1
    assert status["normalize"]["record_count"] == 2
