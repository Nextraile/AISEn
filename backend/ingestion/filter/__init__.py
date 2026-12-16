"""Stage 3: filter normalized records into verdicts and the refined corpus.

Split by role: `version` hashes the version payload both stages agree on,
`ladder` owns the version tag, administrative markers, reasons and the
six-rule ladder, `verify` reconciles the two stage-3 outputs, `stage` runs the
two-pass filter, and `status` reports per-stage counts for `--status`. Nothing
is re-exported here; import the module that owns a name.
"""
