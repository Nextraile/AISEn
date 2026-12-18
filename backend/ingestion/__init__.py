"""Data ingestion for the AISEn backend, run as `python -m ingestion`.

The package writes all four stages: `harvest.py` writes
`data/temp/harvested.jsonl`, `normalize/stage.py` and `filter/stage.py` normalize and filter it into
`refined.json`, `index/build.py` writes the Chroma collection, and `cli/main.py`
sequences them. The package is left out of the serving image and shipped only
through the `tools` Compose profile.
"""
