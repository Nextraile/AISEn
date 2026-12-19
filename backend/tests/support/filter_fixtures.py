"""Shared fixtures for the stage 2/3 filter tests."""

import hashlib
import json

from ingestion.filter import stage as filter_stage, version
from ingestion.normalize.rules import NORMALIZATION_VERSION
from ingestion.support import paths

FILTER_VERSION = version.filter_version()


def normalized_record(
    *, identifier="oai:1", url="https://example.test/1", receipt_index=0,
    title="Judul", description="Abstrak yang cukup panjang untuk dipertahankan.",
    abstract_state="present", abstract_word_count=None, deleted=False,
    dc_type=None, dc_subject=None, dc_language=None, dc_publisher=None, sets=None,
):
    """One `normalized.jsonl` line, the shape stage 2 writes."""
    return {
        "title": title,
        "description": description,
        "creators": ["Penulis"],
        "title_normalized": title,
        "description_normalized": description,
        "url": url,
        "date": "",
        "oai_identifier": identifier,
        "oai_datestamp": "2026-11-28T00:00:00Z",
        "deleted": deleted,
        "abstract_state": abstract_state,
        "abstract_word_count": (
            abstract_word_count
            if abstract_word_count is not None
            else len(description.split())
        ),
        "japanese_detected": False,
        "normalization_log": {},
        "filter_version": FILTER_VERSION,
        "receipt_index": receipt_index,
        "dc_type": list(dc_type or []),
        "dc_subject": list(dc_subject or []),
        "dc_language": list(dc_language or []),
        "dc_publisher": list(dc_publisher or []),
        "sets": list(sets or []),
        "normalization_version": NORMALIZATION_VERSION,
    }


def write_normalized(tmp_path, records):
    """Write `normalized.jsonl` and the matching manifest stage 2 would write."""
    out = paths.pipeline_paths(tmp_path)
    out.normalized.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(
        json.dumps(record, ensure_ascii=False) + "\n" for record in records
    )
    out.normalized.write_text(body, encoding="utf-8")
    # Stage 3 hashes the harvest on disk against the manifest, so the manifest
    # must name the harvest this sandbox actually holds.
    harvested = out.harvested
    harvested.write_text(
        "".join(json.dumps({"receipt_index": r["receipt_index"]}) + "\n" for r in records),
        encoding="utf-8",
    )
    manifest = {
        "input_sha256": hashlib.sha256(harvested.read_bytes()).hexdigest(),
        "record_count": len(records),
        "filter_version": FILTER_VERSION,
    }
    out.normalize_manifest.write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    return out


def run_filter(tmp_path):
    out = paths.pipeline_paths(tmp_path)
    return filter_stage.filter_records(out.normalized, out_paths=out)


def read_verdicts(tmp_path):
    out = paths.pipeline_paths(tmp_path)
    return [
        json.loads(line)
        for line in out.filtered.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def read_refined(tmp_path):
    out = paths.pipeline_paths(tmp_path)
    return json.loads(out.refined.read_text(encoding="utf-8"))
