"""Data ingestion for the AISEn backend, run as `python -m ingestion.ingest`.

The package writes both: `harvest.py` and `sync.py` write `data/documents.json`,
`index.py` writes the Chroma collection, and `ingest.py` sequences them. The
package is left out of the serving image and shipped only through the `tools`
Compose profile.
"""
