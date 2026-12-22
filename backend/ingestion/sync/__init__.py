"""Incremental OAI-PMH 2.0 sync: datestamp arithmetic, durable state, harvest stage.

Split by role: `datestamps` parses and formats OAI datestamps and picks the
window's one-unit overlap, `state` owns the sync paths, failure marker and
watermark reset, and `stage` runs the incremental harvest loop. Nothing is
re-exported here; import the module that owns a name.
"""
