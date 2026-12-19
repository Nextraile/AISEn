"""Stage 2: normalize harvested records into `normalized.jsonl` and its manifest.

Split by role: `rules` holds the six-step fixed-point text rules and the record
shape they produce, `stage` runs the streaming normalize stage and measures the
embedding window, and `audit` reports the keyword layouts the disabled rule
would act on. Nothing is re-exported here; import the module that owns a name.
"""
