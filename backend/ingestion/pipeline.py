"""Normalization: the four-stage pipeline's stage 2 (plan §4, commit 4).

One streaming pass over `TEMP_DIR/harvested.jsonl`, writing `normalized.jsonl`
line for line and a `normalize_manifest.json` beside it. Nothing is filtered and
nothing is dropped: every harvested record becomes one normalized line, so the
two files reconcile by construction and stage 3 can key on `receipt_index`.

The record keeps three deliberate field families. `title`, `description` and
`creators` are the display values exactly as the source published them; they are
what a citation shows. `title_normalized` and `description_normalized` are the
converged texts the embedder and the word counter read, and are never shown.
There is no `creators_normalized`: contributors are metadata only and are never
embedded (plan §3), so a converged copy would be dead data.

The keyword rule ships **disabled** (`KEYWORD_STRIP_ENABLED = False`). The
hypothesis it encodes is unverified against a measured sample, and enabling it
changes the embedded text of a large share of the corpus (plan §4). The audit
below reports the layouts it would act on; it does not act on them.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
from pathlib import Path

from .harvest import _as_list, _first
from .journal import _atomic_write
from .paths import pipeline_paths
from .reporting import ProgressReporter

log = logging.getLogger("aisen.ingest")

# Iterations of the fixed-point loop before the text is kept unconverged
# (plan §4). Five is enough for the nested-entity case the loop exists for.
NORMALIZE_MAX_ITERATIONS = 5

# The normalization rules' own version, independent of the filter ladder.
# Enabling the keyword rule is the canonical reason to bump this: it changes
# embedded text and therefore forces a re-embed of every affected record.
NORMALIZATION_VERSION = "normalize-v1"

# The filter ladder's version. Stage 3 owns the ladder, but `FILTER_VERSION`
# hashes the ladder version together with the normalization version, and stage
# 2 stamps it into every line, so the constant lives here from this commit.
FILTER_LADDER_VERSION = "ladder-v1"

# Matched against the converged description, lowercased and trimmed (plan §4).
PLACEHOLDER_TEXTS = frozenset({
    "", "-", "—", "none", "nihil", "abstrak", "abstract", "tidak ada",
    "belum ada",
})

# Administrative predicates from ladder rule 4 (plan §5). Stage 3 evaluates
# them; they are part of `FILTER_VERSION` and are hashed here.
ADMINISTRATIVE_TITLE_MARKER = "penilaian sejawat"
ADMINISTRATIVE_URL_MARKER = "peer_review"

# The keyword rule is shipped disabled (plan §4). No record's text is stripped
# while this is False, and the affected count is still reported each run.
KEYWORD_STRIP_ENABLED = False

# The fallback layout (d) threshold: with neither a newline nor a `.` after the
# marker and this many words still to come, the text is left unstripped.
KEYWORD_FALLBACK_MIN_WORDS = 20

# A strip wider than this is recorded per record so the largest removals can be
# audited (plan §4).
KEYWORD_AUDIT_MAX_WORDS = 40

# The embedding window is the model's `max_seq_length`, which the plan does not
# measure. `keyword_strip_in_window` is therefore null: unknown, not false.
# Record the measured value before enabling the keyword rule.
EMBEDDING_WINDOW_TOKENS: int | None = None

_KEYWORD_MARKER = re.compile(r"Kata kunci\s*:|Keywords\s*:", re.IGNORECASE)
_AVAILABILITY_MARKER = re.compile(r"NO KETERSEDIAAN", re.IGNORECASE)
_EDGE_PUNCTUATION = ".,-():"
_BYLINE_SEPARATORS = (" - ", ": ")
_CODE_TOKEN = re.compile(r"^[A-Z]{1,3}\d+$")
_OPEN_TO_CLOSE = {'"': '"', "\u201c": "\u201d", "(": ")", "[": "]"}

# Step names, in execution order (plan §4). `steps_fired` records these.
_STEP_HTML = "html_unescape"
_STEP_AVAILABILITY = "availability"
_STEP_KEYWORD = "keyword"
_STEP_TITLE = "title"
_STEP_WHITESPACE = "whitespace"
_STEP_EDGE = "edge_punctuation"


# ---- versions --------------------------------------------------------------
def _filter_payload() -> dict:
    """Everything `FILTER_VERSION` covers, as a plain JSON-able object."""
    return {
        "ladder_version": FILTER_LADDER_VERSION,
        "normalization_version": NORMALIZATION_VERSION,
        "placeholder_texts": sorted(PLACEHOLDER_TEXTS),
        "administrative_title_marker": ADMINISTRATIVE_TITLE_MARKER,
        "administrative_url_marker": ADMINISTRATIVE_URL_MARKER,
    }


def filter_version() -> str:
    """16 hex characters over the sorted payload; no environment feeds it.

    Two machines running the same code produce the same value (plan §5).
    """
    payload = json.dumps(
        _filter_payload(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# ---- the fixed-point loop --------------------------------------------------
def _strip_availability(text: str) -> str:
    """Step 2: `(NO KETERSEDIAAN …)` with its closer, or bare up to `.`/end."""
    while True:
        match = _AVAILABILITY_MARKER.search(text)
        if match is None:
            return text
        start = match.start()
        if start > 0 and text[start - 1] == "(":
            close = text.find(")", match.end())
            if close != -1:
                text = text[: start - 1] + text[close + 1:]
                continue
        period = text.find(".", match.end())
        end = len(text) if period == -1 else period + 1
        text = text[:start] + text[end:]


def _keyword_span(text: str) -> tuple[int, int, str] | None:
    """Where the keyword rule would cut, or None when it would not.

    Returns `(start, end, layout)`. `layout` is (a) the block ends the text,
    (b) an English abstract follows the line boundary, (c) keywords open the
    text or a block follows mid-text, or (d) the fallback where neither a
    newline nor a `.` follows and 20+ words remain -- reported, never stripped.
    """
    match = _KEYWORD_MARKER.search(text)
    if match is None:
        return None
    newline = text.find("\n", match.end())
    period = text.find(".", match.end())
    # Both boundaries are evaluated before whitespace collapse, so CR/LF are
    # still present and a line boundary is available (plan §4). A `.` that
    # belongs to the sentence *before* the marker is not a boundary for it.
    if period != -1 and period < match.start():
        period = -1
    candidates = [index for index in (newline, period) if index != -1]
    if candidates:
        boundary = min(candidates)
        start = match.start()
        if not text[boundary + 1:].strip():
            layout = "a"
        elif newline != -1 and newline == boundary:
            layout = "b"
        else:
            layout = "c"
        return start, boundary + 1, layout
    if not text[match.end():].strip():
        # Keywords end the text: layout (a), with no boundary to find.
        return match.start(), len(text), "a"
    if len(text[match.end():].split()) >= KEYWORD_FALLBACK_MIN_WORDS:
        return match.start(), len(text), "d"
    return None


def _strip_keyword(text: str, log_entry: dict) -> str:
    """Step 3: remove the keyword block, repeatedly, while the rule is enabled."""
    while True:
        span = _keyword_span(text)
        if span is None:
            return text
        start, end, layout = span
        log_entry["keyword_layouts"].add(layout)
        if layout == "d" or not KEYWORD_STRIP_ENABLED:
            # Layout (d) is the fallback: the text is left unstripped and the
            # record counted as affected. With the rule disabled nothing is
            # stripped either -- the span is only observed.
            return text
        log_entry["steps_fired"].add(_STEP_KEYWORD)
        removed_words = len(text[start:end].split())
        log_entry["keyword_strip_max_words"] = max(
            log_entry["keyword_strip_max_words"], removed_words
        )
        text = text[:start] + text[end:]


def _strip_title_byline(text: str) -> str:
    """Step 4: the title rule's cases (a) and (b); (c) is enforced by both."""
    if len(text.split()) < 4:
        return text
    opener = text[:1]
    closer = _OPEN_TO_CLOSE.get(opener)
    if closer and text.endswith(closer) and len(text) > 1:
        inner = text[1:-1].strip()
        if len(inner.split()) >= 4:
            return inner
    for separator in _BYLINE_SEPARATORS:
        head, found, tail = text.partition(separator)
        if not found:
            continue
        # A leading code like `JS-03` carries its own dash; try the last
        # separator too, so the code survives and the byline still goes.
        if separator == " - " and "-" in head:
            later = text.rpartition(separator)
            if later[1] and later[2].strip() and len(later[0]) < 40:
                head, tail = later[0], later[2]
        if not head.strip() or not tail.strip():
            continue
        if len(head) >= 40:
            continue
        has_code = any(
            _CODE_TOKEN.match(part) or _CODE_TOKEN.match(token.replace("-", ""))
            for token in head.split()
            for part in (token, *token.split("-"))
        )
        has_names = "," in head and bool(head.split(",")[0].strip())
        if not (has_code or has_names):
            continue
        if len(tail.split()) < 4:
            continue
        return tail.strip()
    return text


def _collapse_whitespace(text: str) -> str:
    """Step 5: collapse runs of whitespace and trim the edges."""
    return re.sub(r"\s+", " ", text).strip()


def _strip_edge_punctuation(text: str) -> str:
    """Step 6: drop orphan `. , - ( ) :` from both edges, repeatedly."""
    while True:
        stripped = text.strip()
        while stripped and stripped[0] in _EDGE_PUNCTUATION:
            stripped = stripped[1:]
        while stripped and stripped[-1] in _EDGE_PUNCTUATION:
            stripped = stripped[:-1]
        if stripped == text:
            return text
        text = stripped


def _normalize_text(raw: str, log_entry: dict, *, title: bool = False) -> str:
    """Run steps 1-6 in order until the text is byte-identical or 5 iterations.

    Step 3 precedes step 5 on purpose: the keyword rule needs the line boundary
    that whitespace collapse removes (plan §4).
    """
    text = raw
    for iteration in range(1, NORMALIZE_MAX_ITERATIONS + 1):
        before = text
        unescaped = html.unescape(text)
        if unescaped != text:
            log_entry["steps_fired"].add(_STEP_HTML)
        text = unescaped

        stripped = _strip_availability(text)
        if stripped != text:
            log_entry["steps_fired"].add(_STEP_AVAILABILITY)
        text = stripped

        stripped = _strip_keyword(text, log_entry)
        text = stripped

        if title:
            stripped = _strip_title_byline(text)
            if stripped != text:
                log_entry["steps_fired"].add(_STEP_TITLE)
            text = stripped

        stripped = _collapse_whitespace(text)
        if stripped != text:
            log_entry["steps_fired"].add(_STEP_WHITESPACE)
        text = stripped

        stripped = _strip_edge_punctuation(text)
        if stripped != text:
            log_entry["steps_fired"].add(_STEP_EDGE)
        text = stripped

        if text == before:
            log_entry["iterations"] = iteration
            log_entry["converged"] = True
            return text

    log_entry["iterations"] = NORMALIZE_MAX_ITERATIONS
    log_entry["converged"] = False
    return text


# ---- measurement -----------------------------------------------------------
def _abstract_state(description: str, converged: str) -> str:
    """`absent`, `placeholder`, or `present`, on the converged text only."""
    if not description:
        return "absent"
    text = converged.strip().lower()
    if text in PLACEHOLDER_TEXTS:
        return "placeholder"
    tokens = text.split()
    if len(tokens) >= 2 and len(set(tokens)) == 1:
        return "placeholder"
    return "present"


def _word_count(text: str) -> int:
    """`len(text.split())`. Japanese counting is deferred (see below).

    The deferred rule was `max(1, non_space_chars // 2)` when CJK or kana
    characters exceed 25% of non-space characters, setting
    `japanese_detected`; the 25% threshold was unverified and the affected-record
    count was never measured. Every record uses `len(text.split())` and
    `japanese_detected` is always False until that is measured.
    """
    return len(text.split())


def _first_http_url(record: dict) -> str:
    """First `http` URL in `dc:identifier`, then `dc:relation`; `""` otherwise."""
    dc = record.get("dc") or {}
    for field in ("identifier", "relation"):
        for value in _as_list(dc.get(field)):
            if "http" in value:
                return value
    return ""


# ---- one record ------------------------------------------------------------
_STEP_ORDER = (
    _STEP_HTML, _STEP_AVAILABILITY, _STEP_KEYWORD, _STEP_TITLE,
    _STEP_WHITESPACE, _STEP_EDGE,
)


def _new_log_entry() -> dict:
    return {
        "steps_fired": set(),
        "iterations": 0,
        "converged": True,
        "word_delta": 0,
        "keyword_strip_max_words": 0,
        "keyword_strip_in_window": None,
        "keyword_layouts": set(),
    }


def _normalize_record(record: dict, version: str) -> dict:
    """One `normalized.jsonl` line (plan §3)."""
    dc = record.get("dc") or {}
    title = _first(dc.get("title"))
    description = _first(dc.get("description"))
    creators = _as_list(dc.get("creator"))

    title_entry = _new_log_entry()
    description_entry = _new_log_entry()
    title_normalized = _normalize_text(title, title_entry, title=True)
    description_normalized = _normalize_text(description, description_entry)

    converged = title_entry["converged"] and description_entry["converged"]
    iterations = max(title_entry["iterations"], description_entry["iterations"])
    steps = title_entry["steps_fired"] | description_entry["steps_fired"]
    layouts = title_entry["keyword_layouts"] | description_entry["keyword_layouts"]
    strip_max = max(
        title_entry["keyword_strip_max_words"],
        description_entry["keyword_strip_max_words"],
    )
    if not converged:
        log.warning(
            "normalization did not converge",
            extra={"event": "normalize_nonconvergent", "extra_data": {
                "stage": "normalize",
                "id": str(record.get("oai_identifier") or "-"),
                "iterations": iterations,
            }},
        )

    return {
        "title": title,
        "description": description,
        "creators": creators,
        "title_normalized": title_normalized,
        "description_normalized": description_normalized,
        "url": _first_http_url(record),
        "date": _first(dc.get("date")),
        "oai_identifier": str(record.get("oai_identifier") or ""),
        "oai_datestamp": str(record.get("oai_datestamp") or ""),
        "abstract_state": _abstract_state(description, description_normalized),
        "abstract_word_count": _word_count(description_normalized),
        "japanese_detected": False,
        "normalization_log": {
            "steps_fired": [step for step in _STEP_ORDER if step in steps],
            "iterations": iterations,
            "converged": converged,
            "word_delta": (
                _word_count(description_normalized) - _word_count(description)
            ),
            "keyword_strip_max_words": strip_max,
            "keyword_strip_in_window": None,
            "keyword_layouts": sorted(layouts),
        },
        "filter_version": version,
        "receipt_index": int(record.get("receipt_index") or 0),
    }


# ---- the stage -------------------------------------------------------------
def normalize(
    harvested_path: str | Path,
    out_paths=None,
    temp_dir: str | Path | None = None,
    limit: int | None = None,
) -> dict:
    """Normalize `harvested.jsonl` into `normalized.jsonl` and its manifest.

    Streams the input line by line and writes `normalized.jsonl.tmp`, renaming it
    into place once the whole input has been read; the manifest is written the
    same way. `record_count` is counted while writing and reconciled against the
    lines read and the lines written, so a short read fails loudly instead of
    producing a manifest that overstates the corpus.

    `limit` caps the records processed for smoke runs. A limited run writes the
    truncated `normalized.jsonl` but no manifest, because a manifest claiming
    `record_count` for a truncated file would let stage 3 believe the corpus is
    complete.
    """
    harvested = Path(harvested_path)
    out = out_paths if out_paths is not None else pipeline_paths(temp_dir)
    normalized_path = Path(out.normalized)
    manifest_path = Path(out.normalize_manifest)

    if not harvested.exists():
        # Nothing to normalize. `--all` reaches this when the harvest stage
        # produced no artifact; a stage with no input writes nothing rather
        # than failing the run, and says so.
        log.info(
            "normalize skipped: no harvested artifact",
            extra={"event": "normalize_completed", "extra_data": {
                "stage": "normalize",
                "records": 0,
                "status": "empty",
                "source": harvested,
            }},
        )
        return {
            "records": 0,
            "lines_in": 0,
            "keyword_rule_enabled": KEYWORD_STRIP_ENABLED,
            "keyword_affected": 0,
            "keyword_strip_max_words": 0,
            "placeholder_abstracts": 0,
            "nonconvergent": 0,
            "word_delta_total": 0,
            "filter_version": filter_version(),
            "input_sha256": "",
            "manifest_written": False,
        }

    if limit is not None and limit < 1:
        raise ValueError(f"--limit must be >= 1 (got {limit})")
    if limit is not None:
        # A partial artifact beside a whole-corpus manifest is exactly the drift
        # the manifest exists to prevent, so the manifest is refused.
        log.warning(
            "normalize limited run; manifest not written",
            extra={"event": "normalize_limited", "extra_data": {
                "stage": "normalize", "limit": limit,
            }},
        )

    version = filter_version()
    input_sha256 = hashlib.sha256(harvested.read_bytes()).hexdigest()

    lines_in = 0
    records_written = 0
    keyword_affected = 0
    placeholder_abstracts = 0
    nonconvergent = 0
    word_delta_total = 0
    largest_strip = 0

    progress = ProgressReporter("normalize", total=None, message="normalize progress")

    def normalize_snapshot() -> tuple[int, dict[str, object]]:
        return records_written, {
            "keyword_affected": keyword_affected,
            "placeholder_abstracts": placeholder_abstracts,
        }

    normalized_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = normalized_path.with_name(normalized_path.name + ".tmp")
    with harvested.open("r", encoding="utf-8") as source, tmp_path.open(
        "w", encoding="utf-8"
    ) as sink:
        for line in progress.iterate(source, normalize_snapshot):
            stripped = line.strip()
            if not stripped:
                continue
            lines_in += 1
            record = json.loads(stripped)
            normalized = _normalize_record(record, version)
            sink.write(json.dumps(normalized, ensure_ascii=False) + "\n")
            records_written += 1

            entry = normalized["normalization_log"]
            if entry["keyword_layouts"]:
                keyword_affected += 1
            if normalized["abstract_state"] == "placeholder":
                placeholder_abstracts += 1
            if not entry["converged"]:
                nonconvergent += 1
            word_delta_total += entry["word_delta"]
            largest_strip = max(largest_strip, entry["keyword_strip_max_words"])

            progress.report(
                records_written,
                extra={
                    "keyword_affected": keyword_affected,
                    "placeholder_abstracts": placeholder_abstracts,
                },
            )
            if limit is not None and records_written >= limit:
                break
        sink.flush()
        os.fsync(sink.fileno())
    os.replace(tmp_path, normalized_path)

    if limit is None and records_written != lines_in:
        raise RuntimeError(
            f"normalize reconciliation failed for {normalized_path}: "
            f"{lines_in} lines read, {records_written} written"
        )

    manifest = {
        "input_sha256": input_sha256,
        "record_count": records_written,
        "filter_version": version,
    }
    if limit is None:
        _atomic_write(
            manifest_path,
            json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
        )

    log.info(
        "normalize complete",
        extra={"event": "normalize_completed", "extra_data": {
            "stage": "normalize",
            "records": records_written,
            "lines_in": lines_in,
            "keyword_rule_enabled": KEYWORD_STRIP_ENABLED,
            "keyword_affected": keyword_affected,
            "keyword_strip_over_40_words": (
                largest_strip > KEYWORD_AUDIT_MAX_WORDS
            ),
            "keyword_strip_max_words": largest_strip,
            "placeholder_abstracts": placeholder_abstracts,
            "nonconvergent": nonconvergent,
            "word_delta_total": word_delta_total,
            "limited": limit is not None,
            "filter_version": version,
            "out": normalized_path,
        }},
    )
    return {
        "records": records_written,
        "lines_in": lines_in,
        "keyword_rule_enabled": KEYWORD_STRIP_ENABLED,
        "keyword_affected": keyword_affected,
        "keyword_strip_max_words": largest_strip,
        "placeholder_abstracts": placeholder_abstracts,
        "nonconvergent": nonconvergent,
        "word_delta_total": word_delta_total,
        "filter_version": version,
        "input_sha256": input_sha256,
        "manifest_written": limit is None,
    }


# ---- keyword audit ---------------------------------------------------------
def audit_keyword_layouts(
    source_path: str | Path, sample: int = 200
) -> dict[str, int]:
    """Report the keyword layouts in the first `sample` raw records.

    A reporting tool, not a stage: it reads the harvested records (or any file
    with the same `dc` shape) and groups those carrying a keyword marker by
    observed layout -- (a) keywords end the abstract, (b) an English abstract
    follows the line boundary, (c) keywords start the abstract or a block sits
    mid-text, (d) the fallback where neither a newline nor a `.` follows. It
    never edits an artifact and never enables the rule.
    """
    counts = {"a": 0, "b": 0, "c": 0, "d": 0, "none": 0}
    seen = 0
    with Path(source_path).open("r", encoding="utf-8") as handle:
        for line in handle:
            if seen >= sample:
                break
            stripped = line.strip()
            if not stripped:
                continue
            seen += 1
            record = json.loads(stripped)
            text = _first((record.get("dc") or {}).get("description")) or (
                record.get("description") or ""
            )
            span = _keyword_span(text)
            counts["none" if span is None else span[2]] += 1
    log.info(
        "keyword layout audit",
        extra={"event": "normalize_keyword_audit", "extra_data": {
            "stage": "normalize_audit", "sample": seen, **counts,
        }},
    )
    return {"sample": seen, **counts}
