"""Stage 2 text rules: artifact shape, fixed-point loop, keyword, title, measurement."""

import json

import pytest

from ingestion.normalize import rules
from ingestion.normalize.rules import NORMALIZE_MAX_ITERATIONS
from ingestion.normalize.stage import normalize
from ingestion.support import paths

RECORD_FIELDS = {
    "title", "description", "creators", "title_normalized", "description_normalized",
    "url", "date", "oai_identifier", "oai_datestamp", "deleted", "abstract_state",
    "abstract_word_count", "japanese_detected", "normalization_log",
    "filter_version", "receipt_index", "dc_type", "dc_subject", "dc_language",
    "dc_publisher", "sets",
}
LOG_FIELDS = {
    "steps_fired", "iterations", "converged", "word_delta",
    "keyword_strip_max_words", "keyword_strip_in_window", "keyword_layouts",
}


# ---------- helpers ---------------------------------------------------------
def harvested_line(
    *, identifier="oai:1", title="Judul", description="", creators=None,
    date=None, urls=None, relations=None, receipt_index=0, datestamp="2026-11-28",
    dc_type=None, dc_subject=None, dc_language=None, dc_publisher=None, sets=None,
):
    """One `harvested.jsonl` line, the shape stage 1 writes."""
    dc = {
        "title": [title] if title is not None else [],
        "creator": list(creators or []),
        "description": [description] if description is not None else [],
        "date": [date] if date is not None else [],
        "identifier": list(urls if urls is not None else ["https://example.org/1.pdf"]),
        "relation": list(relations or []),
        "type": list(dc_type or []),
        "subject": list(dc_subject or []),
        "language": list(dc_language or []),
        "publisher": list(dc_publisher or []),
    }
    return {
        "oai_identifier": identifier,
        "oai_datestamp": datestamp,
        "deleted": False,
        "sets": list(sets or []),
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


def test_normalize_carries_the_raw_dublin_core_fields(tmp_path):
    # Stage 2 carries these verbatim so stage 3 can write them into
    # `refined.json`; before this they were read by stage 3 but never emitted.
    entry = one(
        tmp_path,
        dc_type=["Article"],
        dc_subject=["Teknik", "Air"],
        dc_language=["id"],
        dc_publisher=["Undip"],
        sets=["undip:article"],
    )
    assert entry["dc_type"] == ["Article"]
    assert entry["dc_subject"] == ["Teknik", "Air"]
    assert entry["dc_language"] == ["id"]
    assert entry["dc_publisher"] == ["Undip"]
    assert entry["sets"] == ["undip:article"]


def test_absent_dublin_core_fields_become_empty_lists_never_none(tmp_path):
    entry = one(tmp_path)
    for key in ("dc_type", "dc_subject", "dc_language", "dc_publisher", "sets"):
        assert key in entry
        assert entry[key] == []
        assert entry[key] is not None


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
    order = rules._STEP_ORDER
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
    monkeypatch.setattr(rules, "KEYWORD_STRIP_ENABLED", True)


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
    assert rules.KEYWORD_STRIP_ENABLED is False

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


def test_keyword_strip_in_window_is_null_only_because_nothing_stripped(tmp_path):
    # With the rule disabled no span is removed, so there is no strip whose
    # place in the window can be judged: the field is `None` because the strip
    # did not fire, not because it is a hardcoded placeholder. Asserting the
    # `steps_fired` fact alongside the field keeps the two from drifting apart.
    write_harvested(
        tmp_path,
        [harvested_line(description="Kata kunci: air, sungai\nAbstrak sesudah.")],
    )
    run_normalize(tmp_path)
    entry = read_normalized(tmp_path)[0]

    assert "keyword" not in entry["normalization_log"]["steps_fired"]
    assert entry["normalization_log"]["keyword_strip_in_window"] is None


# ---------- title rule ------------------------------------------------------
def test_title_rule_a_strips_matching_brackets(tmp_path):
    entry = one(tmp_path, title='"Analisis Kualitas Air Sungai"')
    assert entry["title_normalized"] == "Analisis Kualitas Air Sungai"
    assert "title" in entry["normalization_log"]["steps_fired"]


def test_title_rule_b_strips_a_byline_prefix(tmp_path):
    # `<segment> - ` where the segment carries a code token.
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
def test_reconciliation_failure_is_loud(tmp_path, monkeypatch):
    write_harvested(tmp_path, [harvested_line(identifier="oai:1")])
    original = rules._normalize_record

    def serialize_nothing(record, version):
        original(record, version)
        raise RuntimeError("boom")

    monkeypatch.setattr(rules, "_normalize_record", serialize_nothing)
    with pytest.raises(RuntimeError, match="boom"):
        run_normalize(tmp_path)


@pytest.mark.parametrize(
    "text",
    ["-", "—", "none", "nihil", "abstrak", "abstract", "tidak ada",
     "belum ada", "abstrak abstrak abstrak abstrak"],
)
def test_every_placeholder_text_is_recognized_by_stage_2(tmp_path, ingest_settings, text):
    # The placeholder rule is applied in stage 2; stage 3 trusts `abstract_state`.
    # This pins that the set stage 3 branches on is the one measured in the plan.
    assert rules._abstract_state(text, text) == "placeholder"
