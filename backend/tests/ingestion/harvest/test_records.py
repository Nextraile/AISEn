"""Stage 1: the raw `harvested.jsonl` artifact.

Everything here asserts the contract: one JSON object per line, raw
Dublin Core, a global `receipt_index`, and a `dc_sha256` computed from the `dc`
payload alone. The old array/corpus tests are gone because stage 1 no longer
writes a filtered corpus; it writes `harvested.jsonl` and drops nothing.
"""

import hashlib
import json

from ingestion.harvest import records as records_module
from tests.ingestion.harvest.harvest_helpers import (
    harvest_into,
    read_lines,
    record,
)
from tests.support.fakes import make_metadata


DC_FIELDS = {
    "title", "creator", "subject", "description", "publisher", "contributor",
    "date", "type", "format", "identifier", "source", "language", "relation",
    "coverage", "rights",
}
RECORD_FIELDS = {
    "oai_identifier", "oai_datestamp", "deleted", "sets", "receipt_index",
    "page_sha256", "dc_sha256", "dc",
}


# ---------- dc_sha256 -------------------------------------------------------
def test_dc_sha256_matches_the_plan_formula(tmp_path):
    dc = records_module._dublin_core(
        make_metadata("Judul", "Abstrak " + "x" * 60)
    )
    expected = hashlib.sha256(
        json.dumps(
            {"dc": dc, "deleted": False},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    assert records_module._dc_sha256(dc, False) == expected


def test_dc_sha256_is_stable_for_identical_dc():
    dc = {"title": ["A"], "creator": ["B"]}
    assert records_module._dc_sha256(dc, False) == records_module._dc_sha256(
        dict(dc), False
    )


def test_dc_sha256_changes_when_one_value_changes():
    before = {"title": ["A"], "creator": ["B"]}
    after = {"title": ["A", "C"], "creator": ["B"]}
    assert records_module._dc_sha256(before, False) != records_module._dc_sha256(
        after, False
    )


def test_dc_sha256_includes_the_deleted_flag():
    dc = {"title": ["A"]}
    assert records_module._dc_sha256(dc, False) != records_module._dc_sha256(
        dc, True
    )


# ---------- artifact shape --------------------------------------------------
def test_harvested_line_has_exactly_the_plan_fields(tmp_path):
    harvest_into(tmp_path, target=10, records=[record("oai:1")])

    entry = read_lines(tmp_path)[0]
    assert set(entry) == RECORD_FIELDS
    assert set(entry["dc"]) == DC_FIELDS
