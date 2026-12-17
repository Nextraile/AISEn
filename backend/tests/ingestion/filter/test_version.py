"""`filter_version` reflects the ladder version actually in effect."""

from ingestion.filter import ladder, version


def test_filter_version_hashes_the_ladder_version_that_is_actually_in_effect():
    assert version._filter_payload()["ladder_version"] == "ladder-v1"
    assert ladder.FILTER_LADDER_VERSION == "ladder-v1"
