"""Low-level building blocks shared by the ingestion modules.

This subpackage holds cross-cutting concerns that the stages depend on rather
than own: filesystem paths derived from configuration, the mutable settings
handle that tests redirect, the single-writer ingest lock, and the durable
write helpers. Sibling modules may import each other directly; the rest of the
ingestion package reaches them through this subpackage.
"""
