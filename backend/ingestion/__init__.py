"""Data ingestion for the AISEn backend, run as `python -m ingestion.ingest`.

The package writes all four stages: `harvest.py` writes
`data/temp/harvested.jsonl`, `pipeline.py` normalizes and filters it into
`refined.json`, `index.py` writes the Chroma collection, and `ingest.py`
sequences them. The package is left out of the serving image and shipped only
through the `tools` Compose profile.
"""
