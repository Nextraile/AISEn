"""Fakes shared by the `ingestion/sync/` tests."""

import json

from ingestion.harvest import records as records_module
from ingestion.support import paths
from tests.support.fakes import make_metadata

class FakeSyncRecord:
    def __init__(self, identifier, datestamp, metadata=None, deleted=False):
        self.header = type(
            "Header",
            (),
            {"identifier": identifier, "datestamp": datestamp},
        )()
        self.metadata = metadata
        self.deleted = deleted


class FakeIdentify:
    def __init__(
        self,
        granularity="YYYY-MM-DD",
        earliest="2020-01-01",
        deleted_record="persistent",
    ):
        self.granularity = granularity
        self.earliestDatestamp = earliest
        self.deletedRecord = deleted_record


class FakeSyncClient:
    def __init__(self, records, identify=None):
        self.records = records
        self.identify = identify or FakeIdentify()
        self.request = None

    def Identify(self):
        return self.identify

    def ListRecords(self, **params):
        self.request = params
        return iter(self.records)


def _seed_record(identifier, datestamp, receipt_index=0, title="Judul", deleted=False):
    """One `harvested.jsonl` line, the shape stage 1 writes."""
    dc = {} if deleted else records_module._dublin_core(
        make_metadata(title, "abstract " + "x" * 60)
    )
    return records_module._harvested_record(
        oai_identifier=identifier,
        oai_datestamp=datestamp,
        deleted=deleted,
        sets=[],
        receipt_index=receipt_index,
        page_sha256="",
        dc=dc,
    )


def seed_harvested(temp_dir, records):
    """Write the stage-1 artifact the sync reads as its baseline."""
    harvested = paths.pipeline_paths(temp_dir).harvested
    harvested.parent.mkdir(parents=True, exist_ok=True)
    harvested.write_text(records_module._harvested_lines(records), encoding="utf-8")
    return harvested


def read_harvested(temp_dir):
    harvested = paths.pipeline_paths(temp_dir).harvested
    return [
        json.loads(line)
        for line in harvested.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
