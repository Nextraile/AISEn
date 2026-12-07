"""Stage 2: normalization into `normalized.jsonl` (plan §4, §9).

The contract under test is the plan's, not the implementation's: the fixed-point
loop converges on nested entities, every step runs in the specified order, the
title rule strips only what it says it strips, measurement runs on the converged
text, the keyword rule is shipped disabled, and two runs are byte-identical.
"""

import hashlib
import json

import pytest

from ingestion import ingest, journal, paths
from ingestion import pipeline as pipeline_module
from ingestion.pipeline import (
    NORMALIZE_MAX_ITERATIONS,
    NORMALIZATION_VERSION,
    normalize,
)

RECORD_FIELDS = {
    "title", "description", "creators", "title_normalized", "description_normalized",
    "url", "date", "oai_identifier", "oai_datestamp", "abstract_state",
    "abstract_word_count", "japanese_detected", "normalization_log",
    "filter_version", "receipt_index",
}
LOG_FIELDS = {
    "steps_fired", "iterations", "converged", "word_delta",
    "keyword_strip_max_words", "keyword_strip_in_window", "keyword_layouts",
}


# ---------- helpers ---------------------------------------------------------
def harvested_line(
    *, identifier="oai:1", title="Judul", description="", creators=None,
    date=None, urls=None, relations=None, receipt_index=0, datestamp="2026-11-28",
):
    """One `harvested.jsonl` line, the shape stage 1 writes (plan §3)."""
    dc = {
        "title": [title] if title is not None else [],
        "creator": list(creators or []),
        "description": [description] if description is not None else [],
        "date": [date] if date is not None else [],
        "identifier": list(urls if urls is not None else ["https://example.org/1.pdf"]),
        "relation": list(relations or []),
    }
    return {
        "oai_identifier": identifier,
        "oai_datestamp": datestamp,
        "deleted": False,
        "sets": [],
        "receipt_index": receipt_index,
        "page_sha256": "",
        "dc_sha256": "",
        "dc": dc,
    }


def write_harvested(temp_dir, records):
    path = paths.pipeline_paths(temp_dir).harvested
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )
    return path


def run_normalize(temp_dir, **kwargs):
    harvested = paths.pipeline_paths(temp_dir).harvested
    return normalize(harvested, temp_dir=temp_dir, **kwargs)


def read_normalized(temp_dir):
    path = paths.pipeline_paths(temp_dir).normalized
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def one(temp_dir, **line_kwargs):
    write_harvested(temp_dir, [harvested_line(**line_kwargs)])
    run_normalize(temp_dir)
    return read_normalized(temp_dir)[0]


# ---------- artifact shape --------------------------------------------------
def test_normalized_line_has_exactly_the_plan_fields(tmp_path):
    entry = one(tmp_path, description="short abstract")

    assert set(entry) == RECORD_FIELDS
    assert set(entry["normalization_log"]) == LOG_FIELDS


def test_original_and_converged_text_are_separate_fields(tmp_path):
    entry = one(
        tmp_path,
        title="  Judul   &amp; Subjudul  ",
        description="  Abstract   &amp; text  ",
    )

    # Display values are untouched, including the entity. Stage 1's `_first`
    # already trimmed the edges; the interior spacing and the entity remain.
    assert entry["title"] == "Judul   &amp; Subjudul"
    assert entry["description"] == "Abstract   &amp; text"
    # Converged values are what the embedder reads.
    assert entry["title_normalized"] == "Judul & Subjudul"
    assert entry["description_normalized"] == "Abstract & text"


def test_creators_stay_original_and_have_no_normalized_copy(tmp_path):
    entry = one(tmp_path, creators=["A  B", "C"])

    assert entry["creators"] == ["A  B", "C"]
    assert "creators_normalized" not in entry


def test_url_and_date_rules(tmp_path):
    entry = one(
        tmp_path,
        urls=["not-a-url", "https://example.org/paper.pdf"],
        relations=["https://example.org/rel"],
        date="2021-03-04",
    )
    assert entry["url"] == "https://example.org/paper.pdf"
    assert entry["date"] == "2021-03-04"

    entry = one(tmp_path, urls=["bare-string"], relations=["https://rel/1"])
    assert entry["url"] == "https://rel/1"
    assert entry["date"] == ""  # UNKNOWN_DATE is stage 3's job


# ---------- the fixed-point loop --------------------------------------------
def test_nested_entity_converges(tmp_path):
    entry = one(tmp_path, description="Fish &amp;lt; Chips &amp; Chips")

    assert entry["description_normalized"] == "Fish < Chips & Chips"
    assert entry["normalization_log"]["converged"] is True


def test_step_order_is_keyword_before_whitespace(tmp_path):
    entry = one(
        tmp_path,
        description="Kata kunci: air, sungai\nAbstrak penelitian ini panjang.",
    )
    # The keyword step runs before the collapse, so it is ordered ahead of it.
    # The rule is disabled, so the step fires only as an observation: it does
    # not add itself to `steps_fired`, which is why the step name is checked
    # against the module's declared order rather than a stripped record.
    steps = entry["normalization_log"]["steps_fired"]
    assert "whitespace" in steps
    order = pipeline_module._STEP_ORDER
    assert order.index("keyword") < order.index("whitespace")


def test_availability_marker_is_stripped(tmp_path):
    entry = one(
        tmp_path,
        description="Penelitian ini penting. (NO KETERSEDIAAN) Isi lanjutan ada.",
    )
    assert "NO KETERSEDIAAN" not in entry["description_normalized"]
    assert "availability" in entry["normalization_log"]["steps_fired"]


def test_iterations_are_bounded(tmp_path):
    entry = one(tmp_path, description="plain abstract text here")
    assert 1 <= entry["normalization_log"]["iterations"] <= NORMALIZE_MAX_ITERATIONS


# ---------- keyword rule, enabled for the test -------------------------------
@pytest.fixture
def keyword_enabled(monkeypatch):
    monkeypatch.setattr(pipeline_module, "KEYWORD_STRIP_ENABLED", True)


def test_keyword_block_is_stripped_repeatedly(tmp_path, keyword_enabled):
    entry = one(
        tmp_path,
        description=(
            "Kata kunci: air, sungai\n"
            "Abstrak penelitian ini cukup panjang dan bermakna. "
            "Keywords: water, river."
        ),
    )
    # Both blocks are removed, one per iteration, leaving only the abstract.
    # The trailing `.` is edge punctuation and goes with step 6.
    assert entry["description_normalized"] == (
        "Abstrak penelitian ini cukup panjang dan bermakna"
    )
    assert "keyword" in entry["normalization_log"]["steps_fired"]


def test_layout_b_english_abstract_after_keywords_is_kept(tmp_path, keyword_enabled):
    entry = one(
        tmp_path,
        description=(
            "Kata kunci: air, sungai\n"
            "This study examines water quality without a final period"
        ),
    )
    # No `.` on the abstract line: the newline bounds the strip, not the end.
    assert entry["description_normalized"] == (
        "This study examines water quality without a final period"
    )


def test_layout_a_keywords_end_the_abstract(tmp_path, keyword_enabled):
    entry = one(
        tmp_path,
        description="Penelitian tentang kualitas air sungai. Kata kunci: air, sungai.",
    )
    # The keyword block runs from the marker to the final `.` (layout a); the
    # sentence before it is intact.
    assert entry["description_normalized"] == (
        "Penelitian tentang kualitas air sungai"
    )
    assert "keyword" in entry["normalization_log"]["steps_fired"]


def test_layout_c_keywords_start_the_abstract(tmp_path, keyword_enabled):
    entry = one(
        tmp_path,
        description="Kata kunci: air\nStudi ini meneliti kualitas air sungai.",
    )
    assert entry["description_normalized"] == (
        "Studi ini meneliti kualitas air sungai"
    )


def test_layout_d_fallback_leaves_text_unstripped_and_counts_it(tmp_path):
    long_body = " ".join(["kata"] * 25)
    write_harvested(
        tmp_path,
        [harvested_line(description=f"Kata kunci: {long_body}")],
    )
    stats = run_normalize(tmp_path)
    entry = read_normalized(tmp_path)[0]

    # Neither a newline nor a `.` follows the marker, so nothing is removed.
    assert entry["description_normalized"].startswith("Kata kunci:")
    assert entry["normalization_log"]["keyword_layouts"] == ["d"]
    assert stats["keyword_affected"] == 1


def test_strip_over_40_words_is_logged(tmp_path, keyword_enabled):
    long_block = ", ".join(["kata"] * 45)
    entry = one(
        tmp_path,
        description=f"Kata kunci: {long_block}\nAbstrak setelahnya jelas.",
    )
    assert entry["normalization_log"]["keyword_strip_max_words"] > 40
    assert entry["description_normalized"] == "Abstrak setelahnya jelas"


def test_keyword_rule_is_shipped_disabled(tmp_path):
    assert pipeline_module.KEYWORD_STRIP_ENABLED is False

    write_harvested(
        tmp_path,
        [harvested_line(description="Kata kunci: air, sungai\nAbstrak sesudah.")],
    )
    stats = run_normalize(tmp_path)
    entry = read_normalized(tmp_path)[0]

    # Nothing stripped: the marker is still there -- only whitespace and the
    # trailing period converged.
    assert entry["description_normalized"] == (
        "Kata kunci: air, sungai Abstrak sesudah"
    )
    assert entry["normalization_log"]["steps_fired"].count("keyword") == 0
    # The affected count is still reported.
    assert stats["keyword_rule_enabled"] is False
    assert stats["keyword_affected"] == 1


# ---------- title rule ------------------------------------------------------
def test_title_rule_a_strips_matching_brackets(tmp_path):
    entry = one(tmp_path, title='"Analisis Kualitas Air Sungai"')
    assert entry["title_normalized"] == "Analisis Kualitas Air Sungai"
    assert "title" in entry["normalization_log"]["steps_fired"]


def test_title_rule_b_strips_a_byline_prefix(tmp_path):
    # `<segment> - ` where the segment carries a code token (plan §4 (b)).
    entry = one(tmp_path, title="JS-03: Analisis Kualitas Air Sungai")
    assert entry["title_normalized"] == "Analisis Kualitas Air Sungai"


def test_title_rule_b_strips_a_name_prefix(tmp_path):
    entry = one(tmp_path, title="Kurniawan, Adi: Analisis Kualitas Air Sungai")
    assert entry["title_normalized"] == "Analisis Kualitas Air Sungai"


def test_title_rule_c_leaves_a_name_only_title_untouched(tmp_path):
    entry = one(tmp_path, title="Kurniawan, Adi")
    assert entry["title_normalized"] == "Kurniawan, Adi"


def test_title_rule_c_never_strips_below_four_words(tmp_path):
    entry = one(tmp_path, title="JS-3 - Air Sungai")
    # Only three words remain after the prefix, so the rule declines.
    assert entry["title_normalized"] == "JS-3 - Air Sungai"


def test_title_rule_does_not_touch_description(tmp_path):
    entry = one(tmp_path, title="Analisis Air", description='"Analisis Air dan Tanah"')
    # The title rule is title-only; a bracketed abstract keeps its brackets.
    assert entry["description_normalized"] == '"Analisis Air dan Tanah"'


# ---------- measurement -----------------------------------------------------
def test_word_delta_matches_measurement(tmp_path):
    raw = "  satu  dua   tiga  "
    entry = one(tmp_path, description=raw)
    assert entry["description_normalized"] == "satu dua tiga"
    assert entry["abstract_word_count"] == len(entry["description_normalized"].split())
    assert entry["normalization_log"]["word_delta"] == (
        len(entry["description_normalized"].split()) - len(raw.split())
    )

    # A strip that removes whole words shows up as a negative delta.
    entry = one(
        tmp_path,
        description="Isi abstrak awal and NO KETERSEDIAAN sampai titik. sisa",
    )
    assert entry["normalization_log"]["word_delta"] == (
        len(entry["description_normalized"].split())
        - len(entry["description"].split())
    )
    assert entry["normalization_log"]["word_delta"] < 0


def test_abstract_state_present_placeholder_absent(tmp_path):
    assert one(tmp_path, description="Penelitian yang bermakna.")["abstract_state"] == "present"
    assert one(tmp_path, description="Nihil.")["abstract_state"] == "placeholder"
    assert one(tmp_path, description="kata kata kata")["abstract_state"] == "placeholder"
    assert one(tmp_path, description=None)["abstract_state"] == "absent"


def test_japanese_counting_is_deferred(tmp_path):
    entry = one(tmp_path, description="日本語の 要約 です よ")
    assert entry["japanese_detected"] is False
    assert entry["abstract_word_count"] == len(entry["description_normalized"].split())


# ---------- stage invariants ------------------------------------------------
def test_running_normalize_twice_is_byte_identical(tmp_path):
    write_harvested(
        tmp_path,
        [
            harvested_line(identifier="oai:1", description="Fish &amp;lt; Chips"),
            harvested_line(identifier="oai:2", description="Kata kunci: air\nlanjut"),
        ],
    )
    normalized = paths.pipeline_paths(tmp_path).normalized
    manifest = paths.pipeline_paths(tmp_path).normalize_manifest

    run_normalize(tmp_path)
    first_normalized = normalized.read_bytes()
    first_manifest = manifest.read_bytes()

    run_normalize(tmp_path)

    assert normalized.read_bytes() == first_normalized
    assert manifest.read_bytes() == first_manifest


def test_manifest_has_no_timestamp_and_counts_the_lines(tmp_path):
    write_harvested(
        tmp_path,
        [harvested_line(identifier=f"oai:{i}") for i in range(5)],
    )
    stats = run_normalize(tmp_path)

    manifest = json.loads(
        paths.pipeline_paths(tmp_path).normalize_manifest.read_text(encoding="utf-8")
    )
    lines = paths.pipeline_paths(tmp_path).normalized.read_text(
        encoding="utf-8"
    ).splitlines()

    assert set(manifest) == {"input_sha256", "record_count", "filter_version"}
    assert manifest["record_count"] == len(lines) == stats["records"] == stats["lines_in"]
    harvested = paths.pipeline_paths(tmp_path).harvested
    assert manifest["input_sha256"] == hashlib.sha256(harvested.read_bytes()).hexdigest()
    assert manifest["filter_version"] == pipeline_module.filter_version()


def test_reconciliation_failure_is_loud(tmp_path, monkeypatch):
    write_harvested(tmp_path, [harvested_line(identifier="oai:1")])
    original = pipeline_module._normalize_record

    def serialize_nothing(record, version):
        original(record, version)
        raise RuntimeError("boom")

    monkeypatch.setattr(pipeline_module, "_normalize_record", serialize_nothing)
    with pytest.raises(RuntimeError, match="boom"):
        run_normalize(tmp_path)


# ---------- CLI -------------------------------------------------------------
def test_cli_normalize_flag_runs_the_stage(tmp_path, ingest_settings, monkeypatch):
    ingest_settings(temp_dir=str(tmp_path))
    write_harvested(tmp_path, [harvested_line(identifier="oai:1")])
    monkeypatch.setattr(ingest, "_write_run_summary", lambda **kwargs: None)

    assert ingest.main(["--normalize", "--limit", "1"]) == 0
    assert paths.pipeline_paths(tmp_path).normalized.exists()


def test_cli_limit_writes_no_manifest(tmp_path, ingest_settings, monkeypatch):
    ingest_settings(temp_dir=str(tmp_path))
    write_harvested(
        tmp_path, [harvested_line(identifier=f"oai:{i}") for i in range(4)]
    )
    monkeypatch.setattr(ingest, "_write_run_summary", lambda **kwargs: None)

    assert ingest.main(["--normalize", "--limit", "2"]) == 0
    normalized = paths.pipeline_paths(tmp_path).normalized
    assert len(normalized.read_text(encoding="utf-8").splitlines()) == 2
    # A truncated artifact must not carry a whole-corpus manifest.
    assert not paths.pipeline_paths(tmp_path).normalize_manifest.exists()


def test_cli_target_is_still_the_harvest_target():
    parser = ingest.build_parser()
    args = parser.parse_args(["--harvest", "--target", "7"])
    assert args.target == 7
    # `--target` keeps the `target` dest it always had; `--limit` is separate.
    assert args.limit is None
