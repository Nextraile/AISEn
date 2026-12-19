"""Stage 4: the Chroma index — stable IDs, resumable build, upsert, query.

Split by role: `chroma` owns the `chromadb` and `resolve_device` imports (the
single patch point), `ids` builds stable record IDs, index payloads and the
corpus fingerprint, `state` reads and writes resume state, `backup` copies and
verifies the database with the free-space gate, `vectors` encodes in chunks and
caches the finished rows, and `build`, `upsert`, `delete` and `query` hold the
four entry points. Nothing is re-exported here; import the module that owns a
name.
"""
