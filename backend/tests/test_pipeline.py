"""Stages 2 and 3: normalization into `normalized.jsonl`, filtering.

The contract under test is the plan's, not the implementation's: the fixed-point
loop converges on nested entities, every step runs in the specified order, the
title rule strips only what it says it strips, measurement runs on the converged
text, the keyword rule is shipped disabled, and two runs are byte-identical.

Stage 3 is tested against the same standard: the ladder is first-match-wins with
exactly one reason, version resolution precedes it and is keyed by URL when the
identifier is empty, an identity-less record is never wrongly superseded, there
is no duplicate rule and no word floor, the two outputs reconcile, and a rerun is
byte-identical.
"""

import ast
import hashlib
import json
import sys
import types
from pathlib import Path

import pytest

from ingestion import ingest, journal
from ingestion.harvest import records as harvest
from ingestion import pipeline as pipeline_module
from ingestion.support import durable, paths
from ingestion.pipeline import (
    NORMALIZE_MAX_ITERATIONS,
    NORMALIZATION_VERSION,
    normalize,
)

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


def test_normalize_fsyncs_the_directory_after_renaming(tmp_path, monkeypatch):
    # The rename is made durable by fsyncing the parent directory.
    seen = []
    monkeypatch.setattr(
        durable, "_fsync_directory", lambda directory: seen.append(directory)
    )
    write_harvested(tmp_path, [harvested_line()])

    run_normalize(tmp_path)

    out = paths.pipeline_paths(tmp_path)
    assert out.normalized.parent in seen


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


def test_embedding_window_follows_the_model_and_is_read_once(monkeypatch):
    # The window is read from the model, not hardcoded, and cached: the loader
    # must run once however many strips ask for it.
    calls = []
    monkeypatch.setattr(pipeline_module, "_WINDOW_TOKENS", None)
    monkeypatch.setattr(
        pipeline_module, "_load_window_tokens", lambda: calls.append(1) or 128
    )
    assert pipeline_module._embedding_window_tokens() == 128
    assert pipeline_module._embedding_window_tokens() == 128
    assert len(calls) == 1


def test_load_window_tokens_delegates_to_model_windows(monkeypatch):
    # `_load_window_tokens` reads the effective window through `model_windows`
    # rather than touching `max_seq_length` itself. The model is stubbed at the
    # `sentence_transformers` seam so the test runs without torch.
    class StubTransformer:
        def __init__(self, name, device=None):
            self.max_seq_length = 128

    monkeypatch.setattr(pipeline_module, "_WINDOW_TOKENS", None)
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=StubTransformer),
    )

    assert pipeline_module._load_window_tokens() == 128


def test_embedding_window_refuses_a_value_that_is_not_a_positive_int(monkeypatch):
    # A missing or nonsensical `max_seq_length` must fail loudly, not silently
    # place every stripped span outside an unknown window.
    monkeypatch.setattr(pipeline_module, "_WINDOW_TOKENS", None)
    monkeypatch.setattr(pipeline_module, "_load_window_tokens", lambda: None)
    with pytest.raises(RuntimeError, match="max_seq_length"):
        pipeline_module._embedding_window_tokens()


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


def test_limited_normalize_removes_a_full_runs_manifest(tmp_path):
    write_harvested(
        tmp_path, [harvested_line(identifier=f"oai:{i}") for i in range(4)]
    )
    manifest = paths.pipeline_paths(tmp_path).normalize_manifest

    run_normalize(tmp_path)
    assert manifest.exists()
    assert json.loads(manifest.read_text(encoding="utf-8"))["record_count"] == 4

    run_normalize(tmp_path, limit=2)

    # The truncated file must not sit beside the manifest of the full run: it
    # still validates (it describes an unchanged harvest) and would let stage 3
    # accept a corpus this file no longer holds.
    assert not manifest.exists()


def test_cli_target_is_still_the_harvest_target():
    parser = ingest.build_parser()
    args = parser.parse_args(["--harvest", "--target", "7"])
    assert args.target == 7
    # `--target` keeps the `target` dest it always had; `--limit` is separate.
    assert args.limit is None


# ---------- stage 3: filter ------------------------------------------------
FILTER_VERSION = pipeline_module.filter_version()


def normalized_record(
    *, identifier="oai:1", url="https://example.test/1", receipt_index=0,
    title="Judul", description="Abstrak yang cukup panjang untuk dipertahankan.",
    abstract_state="present", abstract_word_count=None, deleted=False,
    dc_type=None, dc_subject=None, dc_language=None, dc_publisher=None, sets=None,
):
    """One `normalized.jsonl` line, the shape stage 2 writes."""
    return {
        "title": title,
        "description": description,
        "creators": ["Penulis"],
        "title_normalized": title,
        "description_normalized": description,
        "url": url,
        "date": "",
        "oai_identifier": identifier,
        "oai_datestamp": "2026-11-28T00:00:00Z",
        "deleted": deleted,
        "abstract_state": abstract_state,
        "abstract_word_count": (
            abstract_word_count
            if abstract_word_count is not None
            else len(description.split())
        ),
        "japanese_detected": False,
        "normalization_log": {},
        "filter_version": FILTER_VERSION,
        "receipt_index": receipt_index,
        "dc_type": list(dc_type or []),
        "dc_subject": list(dc_subject or []),
        "dc_language": list(dc_language or []),
        "dc_publisher": list(dc_publisher or []),
        "sets": list(sets or []),
        "normalization_version": NORMALIZATION_VERSION,
    }


def write_normalized(tmp_path, records):
    """Write `normalized.jsonl` and the matching manifest stage 2 would write."""
    out = paths.pipeline_paths(tmp_path)
    out.normalized.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(
        json.dumps(record, ensure_ascii=False) + "\n" for record in records
    )
    out.normalized.write_text(body, encoding="utf-8")
    # Stage 3 hashes the harvest on disk against the manifest, so the manifest
    # must name the harvest this sandbox actually holds.
    harvested = out.harvested
    harvested.write_text(
        "".join(json.dumps({"receipt_index": r["receipt_index"]}) + "\n" for r in records),
        encoding="utf-8",
    )
    manifest = {
        "input_sha256": hashlib.sha256(harvested.read_bytes()).hexdigest(),
        "record_count": len(records),
        "filter_version": FILTER_VERSION,
    }
    out.normalize_manifest.write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    return out


def run_filter(tmp_path):
    out = paths.pipeline_paths(tmp_path)
    return pipeline_module.filter_records(out.normalized, out_paths=out)


def read_verdicts(tmp_path):
    out = paths.pipeline_paths(tmp_path)
    return [
        json.loads(line)
        for line in out.filtered.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def read_refined(tmp_path):
    out = paths.pipeline_paths(tmp_path)
    return json.loads(out.refined.read_text(encoding="utf-8"))


@pytest.mark.parametrize("state", ["absent", "placeholder"])
def test_absent_and_placeholder_abstracts_are_rejected(tmp_path, ingest_settings, state):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(tmp_path, [normalized_record(abstract_state=state)])

    stats = run_filter(tmp_path)

    assert stats["kept"] == 0
    verdict = read_verdicts(tmp_path)[0]
    expected = "no_abstract" if state == "absent" else "placeholder_abstract"
    assert verdict["reason"] == expected


@pytest.mark.parametrize(
    "text",
    ["-", "—", "none", "nihil", "abstrak", "abstract", "tidak ada",
     "belum ada", "abstrak abstrak abstrak abstrak"],
)
def test_every_placeholder_text_is_recognized_by_stage_2(tmp_path, ingest_settings, text):
    # The placeholder rule is applied in stage 2; stage 3 trusts `abstract_state`.
    # This pins that the set stage 3 branches on is the one measured in the plan.
    assert pipeline_module._abstract_state(text, text) == "placeholder"


def test_long_abstract_has_no_word_floor(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    long_text = " ".join(f"kata{i}" for i in range(400))
    write_normalized(
        tmp_path,
        [normalized_record(description=long_text, abstract_word_count=400)],
    )

    stats = run_filter(tmp_path)

    assert stats["kept"] == 1
    element = read_refined(tmp_path)[0]
    # Recorded, never rejecting.
    assert element["abstract_word_count"] == 400


@pytest.mark.parametrize(
    "record, expected",
    [
        (
            [normalized_record(identifier="oai:1", receipt_index=0),
             normalized_record(identifier="oai:1", receipt_index=1)],
            ["superseded", None],
        ),
        ([normalized_record(deleted=True)], ["deleted"]),
        ([normalized_record(identifier="", url="")], ["missing_identity"]),
        (
            [normalized_record(title="Lembar penilaian sejawat")],
            ["administrative"],
        ),
        ([normalized_record(abstract_state="absent")], ["no_abstract"]),
        ([normalized_record(abstract_state="placeholder")], ["placeholder_abstract"]),
    ],
)
def test_exactly_one_reason_per_record(
    tmp_path, ingest_settings, record, expected
):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(tmp_path, record)

    run_filter(tmp_path)

    verdicts = read_verdicts(tmp_path)
    assert [verdict["reason"] for verdict in verdicts] == expected
    for verdict in verdicts:
        assert (verdict["verdict"] == "kept") == (verdict["reason"] is None)


def sync_shaped_harvest(*, identifier="oai:1", later_deleted=False):
    """Two versions of one identifier, the shape `--sync` leaves in the harvest.

    Same `oai_identifier`, different abstract text, `receipt_index` 0 and 1, and
    `dc_sha256` computed by the harvester's own function so the fixture cannot
    drift from what stage 1 actually writes.
    """
    lines = []
    for receipt_index, description, deleted in (
        (0, "Abstract versi pertama yang sudah digantikan.", False),
        (1, "Abstract versi kedua yang menggantikan versi pertama.", later_deleted),
    ):
        line = harvested_line(
            identifier=identifier, description=description,
            receipt_index=receipt_index,
        )
        line["deleted"] = deleted
        line["dc_sha256"] = harvest._dc_sha256(line["dc"], deleted)
        lines.append(line)
    return lines


def test_superseded_rule_end_to_end_keeps_only_the_later_version(
    tmp_path, ingest_settings
):
    # Stage 2's real output is what stage 3 sees: no hand-written normalized.jsonl.
    ingest_settings(temp_dir=str(tmp_path))
    write_harvested(tmp_path, sync_shaped_harvest())

    run_normalize(tmp_path)
    stats = run_filter(tmp_path)

    verdicts = read_verdicts(tmp_path)
    assert [v["reason"] for v in verdicts] == ["superseded", None]
    assert stats["kept"] == 1
    refined = read_refined(tmp_path)
    assert len(refined) == 1
    assert refined[0]["receipt_index"] == 1
    assert refined[0]["description"] == (
        "Abstract versi kedua yang menggantikan versi pertama."
    )
    assert stats["kept"] + stats["dropped_total"] == stats["scanned"]
    assert stats["dropped"]["superseded"] == 1


def test_newer_tombstone_supersedes_live_version_end_to_end(
    tmp_path, ingest_settings
):
    # Ladder order is load-bearing here: `superseded` is decided before
    # `deleted`, so the stale live version is superseded and the tombstone is
    # what falls through to `deleted`. Nothing is kept.
    ingest_settings(temp_dir=str(tmp_path))
    write_harvested(tmp_path, sync_shaped_harvest(later_deleted=True))

    run_normalize(tmp_path)
    stats = run_filter(tmp_path)

    verdicts = read_verdicts(tmp_path)
    assert [v["reason"] for v in verdicts] == ["superseded", "deleted"]
    assert stats["kept"] == 0
    assert read_refined(tmp_path) == []
    assert stats["kept"] + stats["dropped_total"] == stats["scanned"]
    assert stats["dropped"]["superseded"] == 1
    assert stats["dropped"]["deleted"] == 1


def test_observed_reason_set_equals_the_six_named_reasons(
    tmp_path, ingest_settings
):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:1", receipt_index=1),
            normalized_record(identifier="oai:2", deleted=True),
            normalized_record(identifier="", url="", receipt_index=2),
            normalized_record(identifier="oai:3", title="penilaian sejawat"),
            normalized_record(identifier="oai:4", abstract_state="absent"),
            normalized_record(identifier="oai:5", abstract_state="placeholder"),
        ],
    )

    run_filter(tmp_path)

    observed = {verdict["reason"] for verdict in read_verdicts(tmp_path)}
    assert observed - {None} == {
        "superseded", "deleted", "missing_identity", "administrative",
        "no_abstract", "placeholder_abstract",
    }
    # One kept record: the first `oai:1` line is superseded by the second.
    assert None in observed


def test_no_duplicate_reason_and_no_duplicate_of_field(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", title="Sama"),
            normalized_record(identifier="oai:2", title="Sama"),
        ],
    )

    run_filter(tmp_path)

    verdicts = read_verdicts(tmp_path)
    assert {verdict["reason"] for verdict in verdicts} == {None}
    for verdict in verdicts:
        assert "duplicate_of" not in verdict
        assert set(verdict) == {
            "oai_identifier", "receipt_index", "verdict", "reason",
            "filter_version",
        }


def test_later_tombstone_supersedes_earlier_live_record(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0, deleted=False),
            normalized_record(identifier="oai:1", receipt_index=1, deleted=True),
        ],
    )

    run_filter(tmp_path)

    assert [v["reason"] for v in read_verdicts(tmp_path)] == ["superseded", "deleted"]


def test_live_record_after_tombstone_is_promoted(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0, deleted=True),
            normalized_record(identifier="oai:1", receipt_index=1, deleted=False),
        ],
    )

    run_filter(tmp_path)

    assert [v["reason"] for v in read_verdicts(tmp_path)] == ["superseded", None]


def test_a_string_receipt_index_is_not_treated_as_superseded(
    tmp_path, ingest_settings
):
    # The only line in the corpus is also the newest version, so it must be
    # kept: comparing the raw string "7" against the stored int 7 rejected it.
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [normalized_record(identifier="oai:1", receipt_index="7")],
    )

    stats = run_filter(tmp_path)

    assert stats["kept"] == 1
    assert stats["dropped"] == {}


def test_a_receipt_index_tie_is_refused(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=4),
            normalized_record(identifier="oai:1", receipt_index=4),
        ],
    )

    with pytest.raises(ValueError) as caught:
        run_filter(tmp_path)

    message = str(caught.value)
    assert "oai:1" in message
    assert "receipt_index 4" in message


def test_same_datestamp_later_receipt_index_wins(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=3),
            normalized_record(identifier="oai:1", receipt_index=9),
        ],
    )

    run_filter(tmp_path)

    assert [v["reason"] for v in read_verdicts(tmp_path)] == ["superseded", None]


def test_latest_is_computed_over_tombstones_too(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    # The tombstone is the newest version; the live record is stale.
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0, deleted=False),
            normalized_record(identifier="oai:1", receipt_index=5, deleted=True),
        ],
    )

    stats = run_filter(tmp_path)

    # The tombstone is the newest version: it survives rule 1 and rule 2 rejects
    # it. The earlier live record is superseded by it, never reaching the rest.
    assert stats["dropped"] == {"superseded": 1, "deleted": 1}


def test_empty_identifiers_with_different_urls_both_survive(
    tmp_path, ingest_settings
):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="", url="https://a.test/x", receipt_index=0),
            normalized_record(identifier="", url="https://b.test/y", receipt_index=1),
        ],
    )

    stats = run_filter(tmp_path)

    assert stats["kept"] == 2
    assert [v["reason"] for v in read_verdicts(tmp_path)] == [None, None]


def test_same_empty_identifier_and_url_collapse_later_wins(
    tmp_path, ingest_settings
):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="", url="https://a.test/x", receipt_index=0),
            normalized_record(identifier="", url="https://a.test/x", receipt_index=1),
        ],
    )

    run_filter(tmp_path)

    assert [v["reason"] for v in read_verdicts(tmp_path)] == ["superseded", None]


def test_identity_less_record_is_missing_identity_not_superseded(
    tmp_path, ingest_settings
):
    ingest_settings(temp_dir=str(tmp_path))
    # Both identifier and url empty: Pass 0 skips it, so rule 1 must not look it
    # up (that would raise KeyError) and rule 3 rejects it.
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="", url="", receipt_index=0),
            normalized_record(identifier="", url="", receipt_index=1),
        ],
    )

    stats = run_filter(tmp_path)

    assert stats["dropped"] == {"missing_identity": 2}


def test_two_passes_reconcile(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1, abstract_state="absent"),
            normalized_record(identifier="oai:3", receipt_index=2),
            normalized_record(identifier="", url="", receipt_index=3),
        ],
    )

    stats = run_filter(tmp_path)

    out = paths.pipeline_paths(tmp_path)
    lines = len(out.filtered.read_text(encoding="utf-8").splitlines())
    refined = read_refined(tmp_path)
    kept = sum(1 for v in read_verdicts(tmp_path) if v["verdict"] == "kept")
    assert lines == stats["scanned"]
    assert len(refined) == kept == stats["kept"]
    assert stats["kept"] == stats["scanned"] - stats["dropped_total"]


def test_refined_json_is_an_array_of_kept_records_in_order(
    tmp_path, ingest_settings
):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0, title="Satu"),
            normalized_record(identifier="oai:2", receipt_index=1, abstract_state="absent"),
            normalized_record(identifier="oai:3", receipt_index=2, title="Tiga"),
        ],
    )

    run_filter(tmp_path)

    refined = read_refined(tmp_path)
    assert isinstance(refined, list)
    assert [element["title"] for element in refined] == ["Satu", "Tiga"]
    # Originals stay original; the converged copies are the embedder's input.
    assert refined[0]["title"] == "Satu"
    assert refined[0]["title_normalized"] == "Satu"
    # `date` falls back to UNKNOWN_DATE when the source had none.
    assert refined[0]["date"] == "Tanggal tidak diketahui"


def test_refined_element_carries_dublin_core_from_harvested_through_filter(
    tmp_path, ingest_settings
):
    # End to end: the harvested `dc` keys and header sets must reach the
    # `refined.json` element, not come back as `[]`. This is the defect.
    ingest_settings(temp_dir=str(tmp_path))
    write_harvested(
        tmp_path,
        [
            harvested_line(
                identifier="oai:1",
                description="Abstrak yang cukup panjang untuk dipertahankan.",
                dc_type=["Article"],
                dc_subject=["Teknik", "Air"],
                dc_language=["id"],
                dc_publisher=["Undip"],
                sets=["undip:article"],
            )
        ],
    )
    run_normalize(tmp_path)
    run_filter(tmp_path)

    element = read_refined(tmp_path)[0]
    assert element["dc_type"] == ["Article"]
    assert element["dc_subject"] == ["Teknik", "Air"]
    assert element["dc_language"] == ["id"]
    assert element["dc_publisher"] == ["Undip"]
    assert element["sets"] == ["undip:article"]


def test_refined_element_dublin_core_is_empty_lists_never_null(
    tmp_path, ingest_settings
):
    # A record with none of the five must still carry the keys as `[]`, never
    # `None` and never missing.
    ingest_settings(temp_dir=str(tmp_path))
    write_harvested(
        tmp_path,
        [
            harvested_line(
                identifier="oai:1",
                description="Abstrak yang cukup panjang untuk dipertahankan.",
            )
        ],
    )
    run_normalize(tmp_path)
    run_filter(tmp_path)

    element = read_refined(tmp_path)[0]
    for key in ("dc_type", "dc_subject", "dc_language", "dc_publisher", "sets"):
        assert key in element
        assert element[key] == []


def test_stage_3_is_byte_identical_on_rerun(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1, abstract_state="absent"),
        ],
    )

    run_filter(tmp_path)
    out = paths.pipeline_paths(tmp_path)
    first_filtered = out.filtered.read_bytes()
    first_refined = out.refined.read_bytes()

    run_filter(tmp_path)

    assert out.filtered.read_bytes() == first_filtered
    assert out.refined.read_bytes() == first_refined


def test_crash_between_renames_leaves_parseable_refined_and_rerun_repairs(
    tmp_path, ingest_settings, monkeypatch
):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1),
        ],
    )
    out = paths.pipeline_paths(tmp_path)

    real_replace = pipeline_module.os.replace
    calls = {"n": 0}

    def crash_on_filtered(src, dst):
        calls["n"] += 1
        # First rename is `refined.json`; crash on the second.
        if calls["n"] == 2:
            raise RuntimeError("simulated crash between renames")
        return real_replace(src, dst)

    monkeypatch.setattr(pipeline_module.os, "replace", crash_on_filtered)
    with pytest.raises(RuntimeError):
        run_filter(tmp_path)
    monkeypatch.setattr(pipeline_module.os, "replace", real_replace)

    # `refined.json` landed and parses; `filtered.jsonl` is absent (stale).
    assert len(read_refined(tmp_path)) == 2
    assert not out.filtered.exists()

    run_filter(tmp_path)
    assert len(read_refined(tmp_path)) == 2
    assert len(read_verdicts(tmp_path)) == 2


def test_stage_3_refuses_a_stale_manifest(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    out = write_normalized(tmp_path, [normalized_record()])
    # The harvest changed after normalize: its hash no longer matches.
    out.harvested.write_text('{"receipt_index": 99}\n', encoding="utf-8")

    with pytest.raises(ValueError) as error:
        run_filter(tmp_path)
    assert "input_sha256" in str(error.value)


def test_stage_3_refuses_a_normalized_file_that_disagrees_with_the_manifest(
    tmp_path, ingest_settings
):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1),
        ],
    )
    out = paths.pipeline_paths(tmp_path)
    # The manifest keeps promising five records; the file holds two.
    manifest = json.loads(out.normalize_manifest.read_text(encoding="utf-8"))
    manifest["record_count"] = 5
    out.normalize_manifest.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError) as error:
        run_filter(tmp_path)
    message = str(error.value)
    assert "5" in message and "2" in message
    assert "truncated" in message
    assert not out.filtered.exists()


def test_filter_accepts_a_matching_count(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1),
        ],
    )

    # Same fixture and honest manifest: the new count check must not reject the
    # normal path.
    run_filter(tmp_path)
    assert len(read_verdicts(tmp_path)) == 2


def test_stage_3_refuses_a_missing_manifest(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    out = write_normalized(tmp_path, [normalized_record()])
    out.normalize_manifest.unlink()

    with pytest.raises(ValueError) as error:
        run_filter(tmp_path)
    assert "normalize_manifest.json" in str(error.value)


def test_stage_3_refuses_a_manifest_from_another_filter_version(
    tmp_path, ingest_settings
):
    ingest_settings(temp_dir=str(tmp_path))
    out = write_normalized(tmp_path, [normalized_record()])
    manifest = json.loads(out.normalize_manifest.read_text(encoding="utf-8"))
    manifest["filter_version"] = "stale0000000000"
    out.normalize_manifest.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError) as error:
        run_filter(tmp_path)
    assert "filter_version" in str(error.value)


def test_stage_3_refuses_outputs_that_disagree_on_line_count(
    tmp_path, ingest_settings
):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1),
        ],
    )
    run_filter(tmp_path)
    out = paths.pipeline_paths(tmp_path)
    # Drop one verdict line: the pair now disagrees.
    lines = out.filtered.read_text(encoding="utf-8").splitlines()
    out.filtered.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")

    with pytest.raises(ValueError) as error:
        pipeline_module.verify_outputs(temp_dir=str(tmp_path))
    assert "disagree" in str(error.value)


def test_filter_version_hashes_the_ladder_version_that_is_actually_in_effect():
    assert pipeline_module._filter_payload()["ladder_version"] == "ladder-v1"
    assert pipeline_module.FILTER_LADDER_VERSION == "ladder-v1"


def test_pipeline_defines_each_ladder_constant_once():
    source_path = Path(pipeline_module.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    assigned = [
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    ]
    for name in (
        "FILTER_LADDER_VERSION",
        "ADMINISTRATIVE_TITLE_MARKER",
        "ADMINISTRATIVE_URL_MARKER",
    ):
        assert assigned.count(name) == 1, name


def test_stage_3_refuses_outputs_that_disagree_on_filter_version(
    tmp_path, ingest_settings
):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(tmp_path, [normalized_record()])
    run_filter(tmp_path)
    out = paths.pipeline_paths(tmp_path)
    refined = json.loads(out.refined.read_text(encoding="utf-8"))
    refined[0]["filter_version"] = "stale0000000000"
    out.refined.write_text(json.dumps(refined), encoding="utf-8")

    with pytest.raises(ValueError) as error:
        pipeline_module.verify_outputs(temp_dir=str(tmp_path))
    assert "filter_version" in str(error.value)


def test_verify_outputs_detects_stale_pair_with_matching_counts(
    tmp_path, ingest_settings
):
    # The crash-between-renames case: stale `filtered.jsonl`, fresh
    # `refined.json`, same line count and same kept count over a different set.
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1),
        ],
    )
    run_filter(tmp_path)
    out = paths.pipeline_paths(tmp_path)
    # Swap the identity on one kept verdict line: counts stay identical, the
    # records do not.
    verdicts = read_verdicts(tmp_path)
    for verdict in verdicts:
        if verdict["verdict"] == "kept" and verdict["oai_identifier"] == "oai:1":
            verdict["oai_identifier"] = "oai:stale"
    out.filtered.write_text(
        "".join(json.dumps(v) + "\n" for v in verdicts), encoding="utf-8"
    )

    with pytest.raises(ValueError) as error:
        pipeline_module.verify_outputs(temp_dir=str(tmp_path))
    assert "disagree" in str(error.value)
    assert "oai:stale" in str(error.value)


def test_verify_outputs_accepts_an_honest_pair(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1),
        ],
    )
    run_filter(tmp_path)

    # An honest pair passes; the identity check must not over-reject.
    pipeline_module.verify_outputs(temp_dir=str(tmp_path))


def test_verify_outputs_detects_reordered_kept_sequence(tmp_path, ingest_settings):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1),
        ],
    )
    run_filter(tmp_path)
    out = paths.pipeline_paths(tmp_path)
    # Same kept records, reversed order: identities differ in sequence.
    verdicts = read_verdicts(tmp_path)
    kept = [v for v in verdicts if v["verdict"] == "kept"]
    rejected = [v for v in verdicts if v["verdict"] != "kept"]
    out.filtered.write_text(
        "".join(json.dumps(v) + "\n" for v in list(reversed(kept)) + rejected),
        encoding="utf-8",
    )

    with pytest.raises(ValueError) as error:
        pipeline_module.verify_outputs(temp_dir=str(tmp_path))
    assert "disagree" in str(error.value)


def test_verify_outputs_validates_the_given_out_paths(tmp_path, ingest_settings):
    # Non-default filenames: the default names under the same directory must be
    # ignored, and the paths passed in are the ones read.
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [normalized_record(identifier="oai:1", receipt_index=0)],
    )
    run_filter(tmp_path)
    default = paths.pipeline_paths(tmp_path)
    custom = paths.PipelinePaths(
        harvested=default.harvested,
        normalized=default.normalized,
        normalize_manifest=default.normalize_manifest,
        filtered=tmp_path / "custom_filtered.jsonl",
        refined=tmp_path / "custom_refined.json",
    )
    custom.filtered.write_text(default.filtered.read_text(encoding="utf-8"), encoding="utf-8")
    custom.refined.write_text(default.refined.read_text(encoding="utf-8"), encoding="utf-8")
    # Break the default pair: only the given paths are honest.
    default.refined.write_text("[]", encoding="utf-8")

    # Honest given pair passes even though the default names are broken.
    pipeline_module.verify_outputs(out_paths=custom)

    # Break the given pair instead: it must be the one reported.
    custom.refined.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError) as error:
        pipeline_module.verify_outputs(out_paths=custom)
    assert "custom_filtered.jsonl" in str(error.value)


def test_cli_filter_flag_runs_the_stage(tmp_path, ingest_settings, monkeypatch):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(tmp_path, [normalized_record()])
    monkeypatch.setattr(ingest, "_write_run_summary", lambda **kwargs: None)

    assert ingest.main(["--filter"]) == 0
    assert paths.pipeline_paths(tmp_path).filtered.exists()
    assert paths.pipeline_paths(tmp_path).refined.exists()


def test_cli_status_prints_per_stage_counts(tmp_path, ingest_settings, capsys):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(
        tmp_path,
        [
            normalized_record(identifier="oai:1", receipt_index=0),
            normalized_record(identifier="oai:2", receipt_index=1, abstract_state="absent"),
        ],
    )
    run_filter(tmp_path)

    assert ingest.main(["--status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["filter"]["scanned"] == 2
    assert status["filter"]["kept"] == 1
    assert status["filter"]["dropped_total"] == 1
    assert status["normalize"]["record_count"] == 2

