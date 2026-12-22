"""Stage 1: OAI-PMH 2.0 record parsing and the resumable full harvest.

Split by role: `records` builds the raw Dublin Core record shape, `xml` repairs
pages and reads the OAI response, `client` wraps sickle with retries and repair,
`page_state` reads and writes the resume state, and `stage` runs the harvest
loop. Nothing is re-exported here; import the module that owns a name.
"""
