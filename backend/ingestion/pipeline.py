"""Stages 2 and 3 of the four-stage pipeline: normalize, then filter.

**Stage 2 — normalize.** One streaming pass over
`TEMP_DIR/harvested.jsonl`, writing `normalized.jsonl` line for line and a
`normalize_manifest.json` beside it. Nothing is filtered and nothing is dropped:
every harvested record becomes one normalized line, so the two files reconcile
by construction and stage 3 can key on `receipt_index`.

The record keeps three deliberate field families. `title`, `description` and
`creators` are the display values exactly as the source published them; they are
what a citation shows. `title_normalized` and `description_normalized` are the
converged texts the embedder and the word counter read, and are never shown.
There is no `creators_normalized`: contributors are metadata only and are never
embedded, so a converged copy would be dead data.

The keyword rule ships **disabled** (`KEYWORD_STRIP_ENABLED = False`). The
hypothesis it encodes is unverified against a measured sample, and enabling it
changes the embedded text of a large share of the corpus. The audit
below reports the layouts it would act on; it does not act on them.

**Stage 3 — filter.** Two passes over `normalized.jsonl`, the corpus
never held in memory: Pass 0 resolves versions into `latest`, the write pass
decides each record with the six-rule ladder and writes `filtered.jsonl` (one
verdict per record) and `refined.json` (the kept records, streamed as a JSON
array). Version resolution precedes the ladder and is keyed by URL when the
identifier is empty, so identifier-less records with distinct URLs are not
collapsed into one bucket. There is no content-duplicate rule and no word
floor: measured on the 2026-12-05 enumeration a duplicate key formed zero
groups of two or more, and the embedder does not use a word count.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
from pathlib import Path

from common.model_window import model_windows

from .harvest.records import UNKNOWN_DATE, _as_list, _first
from .support import durable
from .support.paths import pipeline_paths
from .reporting import ProgressReporter

log = logging.getLogger("aisen.ingest")

# Iterations of the fixed-point loop before the text is kept unconverged.
# Five is enough for the nested-entity case the loop exists for.
NORMALIZE_MAX_ITERATIONS = 5

# The normalization rules' own version, independent of the filter ladder.
# Enabling the keyword rule is the canonical reason to bump this: it changes
# embedded text and therefore forces a re-embed of every affected record.
NORMALIZATION_VERSION = "normalize-v1"

# Matched against the converged description, lowercased and trimmed.
PLACEHOLDER_TEXTS = frozenset({
    "", "-", "—", "none", "nihil", "abstrak", "abstract", "tidak ada",
    "belum ada",
})

# The keyword rule is shipped disabled. No record's text is stripped
# while this is False, and the affected count is still reported each run.
KEYWORD_STRIP_ENABLED = False

# The fallback layout (d) threshold: with neither a newline nor a `.` after the
# marker and this many words still to come, the text is left unstripped.
KEYWORD_FALLBACK_MIN_WORDS = 20

# A strip wider than this is recorded per record so the largest removals can be
# audited.
KEYWORD_AUDIT_MAX_WORDS = 40

# The embedding window is the loaded model's `max_seq_length`, read once at run
# time rather than hardcoded, so a model swap moves the window with it. It is
# NOT the tokenizer's own `model_max_length`: measured 2026-12-10 on
# sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2,
# `AutoTokenizer(...).model_max_length` is 512 while the model truncates at 128,
# and encode() discards everything past that (a 632-token text and its 128-token
# prefix produce the same vector, max_abs_diff 0.0). `keyword_strip_in_window`
# reads this value instead of assuming it. The rule itself stays disabled (see
# KEYWORD_STRIP_ENABLED); enabling it also bumps NORMALIZATION_VERSION.
_WINDOW_TOKENS: int | None = None

_KEYWORD_MARKER = re.compile(r"Kata kunci\s*:|Keywords\s*:", re.IGNORECASE)
_AVAILABILITY_MARKER = re.compile(r"NO KETERSEDIAAN", re.IGNORECASE)
_EDGE_PUNCTUATION = ".,-():"
_BYLINE_SEPARATORS = (" - ", ": ")
_CODE_TOKEN = re.compile(r"^[A-Z]{1,3}\d+$")
_OPEN_TO_CLOSE = {'"': '"', "\u201c": "\u201d", "(": ")", "[": "]"}

# Lazily-built model tokenizer, used only to place a stripped span against
# `_embedding_window_tokens()`. Kept out of import time and out of the disabled
# path so the pipeline stays importable (and the suite runnable) without torch.
_TOKENIZER = None


def _token_count(text: str) -> int:
    """Token count of `text` under the embedding model's own tokenizer."""
    global _TOKENIZER
    if _TOKENIZER is None:
        from transformers import AutoTokenizer  # lazy: only when a strip fires

        from common.config import SETTINGS

        _TOKENIZER = AutoTokenizer.from_pretrained(SETTINGS.model_name)
    return len(_TOKENIZER(text, add_special_tokens=True)["input_ids"])


def _load_window_tokens() -> int | None:
    """The effective window of the configured embedding model, or `None`.

    Validation stays in `_embedding_window_tokens()`: this narrow helper returns
    whatever the model reports, and the encoder's ceiling is deliberately not
    part of it -- `keyword_strip_in_window` places a span against the effective
    window alone.
    """
    from sentence_transformers import SentenceTransformer  # lazy: only on a strip

    from common.config import SETTINGS

    # The window is device-independent, so read it on the CPU rather than
    # allocating VRAM briefly just to learn an integer.
    model = SentenceTransformer(SETTINGS.model_name, device="cpu")
    effective, _ceiling = model_windows(model)
    return effective


def _embedding_window_tokens() -> int:
    """The loaded model's own `max_seq_length`, read once and cached.

    Lazy and off the disabled path, like `_TOKENIZER`, so the pipeline stays
    importable -- and the suite runnable -- without torch.
    """
    global _WINDOW_TOKENS
    if _WINDOW_TOKENS is None:
        value = _load_window_tokens()
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise RuntimeError(
                f"embedding model reports max_seq_length={value!r}; the keyword "
                "window cannot be placed against a non-positive integer"
            )
        _WINDOW_TOKENS = value
    return _WINDOW_TOKENS


# Step names, in execution order. `steps_fired` records these.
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

    Two machines running the same code produce the same value.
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
    # still present and a line boundary is available. A `.` that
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
        if log_entry["keyword_strip_start_tokens"] is None:
            # Token position of the strip inside the description, measured
            # once, before the first removal. The embedder reads
            # `"{title}. {description}"`, so the record's start token is this
            # plus the title; `_normalize_record` adds that. Only the enabled
            # branch ever tokenizes, so the model-free suite never loads a
            # tokenizer.
            log_entry["keyword_strip_start_tokens"] = _token_count(text[:start])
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
    that whitespace collapse removes.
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
        "keyword_strip_start_tokens": None,
        "keyword_layouts": set(),
    }


def _normalize_record(record: dict, version: str) -> dict:
    """One `normalized.jsonl` line."""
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
    # Whether a stripped span began inside the embedding window, i.e. whether
    # removing it actually changes what the embedder reads. `None` when nothing
    # was stripped -- the rule is disabled (shipped state), the record has no
    # marker, or layout (d) left the text alone -- because there is no span
    # whose place in the window can be judged. Not a placeholder: it is derived
    # from whether the strip actually fired, so it cannot silently drift back to
    # a bare `None` while a strip did happen.
    if _STEP_KEYWORD in steps:
        title_tokens = _token_count(f"{title_normalized}. ")
        strip_in_window = (
            title_tokens + description_entry["keyword_strip_start_tokens"]
            < _embedding_window_tokens()
        )
    else:
        strip_in_window = None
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
        # Raw Dublin Core carried through verbatim: stage 3 writes
        # them into `refined.json` and stage 4 copies them into metadata.
        # Always lists, never None, so no `refined.json` element carries null.
        "dc_type": _as_list(dc.get("type")),
        "dc_subject": _as_list(dc.get("subject")),
        "dc_language": _as_list(dc.get("language")),
        "dc_publisher": _as_list(dc.get("publisher")),
        "sets": _as_list(record.get("sets")),
        # Stage 3 rule 2 reads this; dropping it here made every tombstone
        # keepable, so stage 3 could never reject a deleted record.
        "deleted": bool(record.get("deleted")),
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
            "keyword_strip_in_window": strip_in_window,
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
    truncated `normalized.jsonl` but no manifest, and deletes the manifest a
    previous full run left behind: a manifest claiming `record_count` for a
    truncated file would let stage 3 believe the corpus is complete, so stage 3
    finds no manifest and refuses rather than trusting a stale count.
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
        # the manifest exists to prevent, so a previous run's manifest is removed
        # at the end of this run.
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
    durable._fsync_directory(normalized_path.parent)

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
        durable._atomic_write(
            manifest_path,
            json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
        )
    else:
        # A limited run wrote a truncated `normalized.jsonl`. Remove the manifest
        # a previous full run left behind: it still validates (it describes the
        # harvest, which this run did not touch), so leaving it would let stage 3
        # accept a corpus this file no longer holds.
        manifest_path.unlink(missing_ok=True)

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


# ---- stage 3: filter -------------------------------------------------------
# The ladder's version, part of `filter_version()`'s digest. Bump it when the
# rules change: `filter_version()` hashes it, so a rule change without a bump
# would let a stale `filtered.jsonl` and `refined.json` pair pass reconciliation.
# Every version tag in the ingestion code is `<stem>-v<major>`: `normalize-v1`,
# `ladder-v1`, `harvested-v1`, `oai-sha256-v1`.
FILTER_LADDER_VERSION = "ladder-v1"

# The administrative predicates (rule 4). Lowercased comparison on both sides.
ADMINISTRATIVE_TITLE_MARKER = "penilaian sejawat"
ADMINISTRATIVE_URL_MARKER = "peer_review"

# Exactly one reason per record, in ladder order. `None` is a kept
# record. The order here is the order the ladder evaluates in.
FILTER_REASONS = (
    "superseded",
    "deleted",
    "missing_identity",
    "administrative",
    "no_abstract",
    "placeholder_abstract",
)

# The `_index_payload` metadata keys a `refined.json` element must carry, so
# stage 4 can rebuild the Chroma metadata without re-deriving it.
REFINED_METADATA_KEYS = (
    "title", "creators", "url", "description", "date", "oai_identifier",
    "oai_datestamp",
)


def _version_key(record: dict) -> str | None:
    """The identity a record's versions share.

    `url:<url>` when the identifier is empty, the identifier otherwise. `None`
    when both are empty: such a record has no identity to resolve, is absent
    from `latest`, and rule 1 is not evaluated for it. Keying a bare `""` would
    put every identifier-less record in one bucket and wrongly supersede all but
    the last.
    """
    identifier = str(record.get("oai_identifier") or "")
    if identifier:
        return identifier
    url = str(record.get("url") or "")
    if url:
        return "url:" + url
    return None


def _receipt_index(record: dict) -> int:
    """The record's `receipt_index` as an int, the one coercion Pass 0 and rule 1 share.

    Pass 0 stores this int; rule 1 must compare the same value. Reading the raw
    field there made a string `"7"` unequal to the stored `7`, so the newest
    version was rejected as `superseded`.
    """
    return int(record.get("receipt_index") or 0)


def _filter_reason(record: dict, latest: dict[str, int]) -> str | None:
    """First matching ladder rule, or `None` for a kept record."""
    key = _version_key(record)
    receipt_index = _receipt_index(record)
    # Rule 1. Not evaluated for an identity-less record: `latest[key]` would
    # raise `KeyError`, and such a record is rule 3's to reject.
    if key is not None:
        if receipt_index != latest.get(key):
            return "superseded"
    if record.get("deleted"):
        return "deleted"
    if key is None:
        return "missing_identity"
    title = str(record.get("title") or "").lower()
    url = str(record.get("url") or "").lower()
    if (
        ADMINISTRATIVE_TITLE_MARKER in title
        or ADMINISTRATIVE_URL_MARKER in url
    ):
        return "administrative"
    state = record.get("abstract_state")
    if state == "absent":
        return "no_abstract"
    if state == "placeholder":
        return "placeholder_abstract"
    return None


def _iter_records(path: Path):
    """Yield each parsed record in file order; a blank line is skipped."""
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if stripped:
                yield json.loads(stripped)


def _refined_element(record: dict, version: str) -> dict:
    """The `refined.json` element for a kept record.

    The seven `_index_payload` metadata keys, kept as the record already holds
    them (`title`/`description` original, `date` falling back to `UNKNOWN_DATE`
    when absent), plus the converged copies and the source metadata stage 4
    records. `creators` is normalized to the list `_index_payload` joins.
    """
    element = {
        "title": record["title"],
        "creators": _as_list(record.get("creators")),
        "url": record.get("url", ""),
        "description": record["description"],
        "date": _first(record.get("date"), UNKNOWN_DATE),
        "oai_identifier": str(record.get("oai_identifier") or ""),
        "oai_datestamp": str(record.get("oai_datestamp") or ""),
        "title_normalized": record.get("title_normalized", record["title"]),
        "description_normalized": record.get(
            "description_normalized", record["description"]
        ),
        "abstract_word_count": int(record.get("abstract_word_count") or 0),
        "dc_type": _as_list(record.get("dc_type")),
        "dc_subject": _as_list(record.get("dc_subject")),
        "dc_language": _as_list(record.get("dc_language")),
        "dc_publisher": _as_list(record.get("dc_publisher")),
        "sets": _as_list(record.get("sets")),
        "filter_version": version,
        "normalization_version": record.get(
            "normalization_version", NORMALIZATION_VERSION
        ),
        "receipt_index": int(record.get("receipt_index") or 0),
    }
    return element

def _read_normalize_manifest(path: Path) -> dict:
    """The manifest stage 2 wrote, or a refusal naming the file."""
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(
            f"{path} is missing: run --normalize before --filter"
        ) from None
    except (OSError, ValueError) as error:
        raise ValueError(
            f"{path} cannot be read as JSON: {type(error).__name__}: {error}. "
            "Re-run --normalize to rebuild it."
        ) from None
    if not isinstance(manifest, dict):
        raise ValueError(f"{path} is not a JSON object; re-run --normalize")
    return manifest


def _count_jsonl_lines(path: Path) -> int:
    with path.open("r", encoding="utf-8") as handle:
        return sum(1 for line in handle if line.strip())


def _read_verdict_header(path: Path) -> tuple[int, str | None]:
    """The first verdict line's version, and the line count, of a verdict file.

    Returns `(lines, filter_version)`. An empty file has no version; the
    disagreement check treats that as a mismatch rather than a pass.
    """
    lines = 0
    version: str | None = None
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            lines += 1
            if version is None:
                version = str(json.loads(stripped).get("filter_version") or "")
    return lines, version


def _count_json_array(path: Path) -> tuple[int, str | None]:
    """Count the elements of a streamed JSON array without holding it.

    Returns `(records, filter_version)` from the first element. A file that
    does not parse is a refusal, not a silent zero.
    """
    records = 0
    version: str | None = None
    decoder = json.JSONDecoder()
    with path.open("r", encoding="utf-8") as handle:
        text = handle.read()
    position = 0
    length = len(text)
    while position < length and text[position] in " \t\r\n":
        position += 1
    if position >= length or text[position] != "[":
        raise ValueError(f"{path} is not a JSON array")
    position += 1
    while position < length:
        while position < length and text[position] in " \t\r\n,":
            position += 1
        if position >= length:
            break
        if text[position] == "]":
            position += 1
            break
        element, position = decoder.raw_decode(text, position)
        records += 1
        if version is None:
            version = str(element.get("filter_version") or "")
    return records, version


def _count_kept_verdicts(path: Path) -> int:
    """Count `kept` verdict lines, so the pair check does not need a kept count."""
    kept = 0
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if stripped and json.loads(stripped).get("verdict") == "kept":
                kept += 1
    return kept


def _iter_verdict_identities(path: Path):
    """Yield each `kept` verdict's `(oai_identifier, receipt_index)`, in order."""
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            verdict = json.loads(stripped)
            if verdict.get("verdict") == "kept":
                yield (
                    str(verdict.get("oai_identifier") or ""),
                    int(verdict.get("receipt_index") or 0),
                )


def _read_refined_identities(path: Path) -> tuple[int, str | None, list[tuple[str, int]]]:
    """Parse `refined.json` once: `(records, filter_version, identities)`."""
    data = json.loads(path.read_text(encoding="utf-8"))
    version = str(data[0].get("filter_version") or "") if data else None
    identities = [
        (str(e.get("oai_identifier") or ""), int(e.get("receipt_index") or 0))
        for e in data
    ]
    return len(data), version, identities


def _read_identities(iterator) -> tuple[int, list[tuple[str, int]]]:
    """Drain an identity iterator into `(count, identities)`."""
    identities = list(iterator)
    return len(identities), identities


def verify_outputs(
    *, temp_dir: str | Path | None = None, out_paths=None
) -> None:
    """Refuse when the two stage-3 outputs disagree.

    The pair is validated on `filtered.jsonl` and `refined.json` together: the
    verdict line count must equal the input line count (every record decided),
    the `kept` verdicts' `(oai_identifier, receipt_index)` must equal
    `refined.json`'s in file order, and both must carry this code's
    `filter_version`. The identity sequence catches a crash between the renames,
    where a stale `filtered.jsonl` beside a fresh `refined.json` can hold the
    same counts over a different set of records; reordering is caught too.

    `out_paths`, when given, names the exact artifacts to validate. Otherwise
    the default filenames are derived under `temp_dir`; a caller passing
    non-default artifact paths must pass them, or the default names in that
    directory are checked instead.
    """
    out_paths = out_paths or pipeline_paths(temp_dir)
    version = filter_version()
    try:
        filtered_lines, filtered_version = _read_verdict_header(out_paths.filtered)
        refined_records, refined_version, refined_ids = _read_refined_identities(
            out_paths.refined
        )
        normalized_lines = _count_jsonl_lines(out_paths.normalized)
    except FileNotFoundError as error:
        raise ValueError(
            f"{error.filename} is missing: run --filter to produce the pair"
        ) from None

    if filtered_version != version:
        raise ValueError(
            f"{out_paths.filtered} has filter_version {filtered_version!r}, "
            f"this code is {version!r}: the outputs are stale; re-run --filter"
        )
    if refined_records and refined_version != version:
        raise ValueError(
            f"{out_paths.refined} has filter_version {refined_version!r}, "
            f"this code is {version!r}: the outputs are stale; re-run --filter"
        )
    if filtered_lines != normalized_lines:
        raise ValueError(
            f"{out_paths.filtered} has {filtered_lines} lines but "
            f"{out_paths.normalized} has {normalized_lines}: the verdicts and "
            "the input disagree; re-run --filter"
        )
    # Same count is not the same pair: compare which records, in order, so a
    # stale `filtered.jsonl` over a changed harvest cannot pass. `zip` stops at
    # the shorter side, so lengths are compared before the sequence.
    kept_verdicts, verdict_ids = _read_identities(
        _iter_verdict_identities(out_paths.filtered)
    )
    if kept_verdicts != refined_records:
        raise ValueError(
            f"{out_paths.filtered} has {kept_verdicts} kept verdicts but "
            f"{out_paths.refined} has {refined_records} records: the two "
            "outputs disagree; re-run --filter"
        )
    for position, (verdict_id, refined_id) in enumerate(
        zip(verdict_ids, refined_ids), start=1
    ):
        if verdict_id != refined_id:
            raise ValueError(
                f"{out_paths.filtered} kept verdict {position} is {verdict_id!r} "
                f"but {out_paths.refined} record {position} is {refined_id!r}: "
                "the two outputs disagree; re-run --filter"
            )


def filter_records(
    source_path: str | Path,
    *,
    out_paths=None,
    temp_dir: str | Path | None = None,
) -> dict:
    """Run stage 3: resolve versions, apply the ladder, write both outputs.

    Two passes over `normalized.jsonl`, the corpus never held in memory. Pass 0
    builds `latest {key: max(receipt_index)}` over every line, tombstones
    included. The write pass re-derives the same map and decides each record,
    appending a verdict line to `filtered.jsonl.tmp` and, when kept, a streamed
    element to `refined.json.tmp` in the same iteration. Both are fsynced, then
    `refined.json` is renamed first and `filtered.jsonl` second: a crash between
    the renames leaves a valid `refined.json`, and the stale `filtered.jsonl` is
    harmless because the rerun repairs both.

    Refuses -- rather than guesses -- when the normalize manifest is missing,
    when its `input_sha256` no longer matches `harvested.jsonl` on disk, when
    its `filter_version` differs from this code's, when its `record_count`
    disagrees with the lines `normalized.jsonl` actually holds, or when
    `filtered.jsonl` and `refined.json` disagree on line count, input hash or
    `filter_version`.
    """
    source_path = Path(source_path)
    out_paths = out_paths or pipeline_paths(temp_dir)
    version = filter_version()

    manifest = _read_normalize_manifest(out_paths.normalize_manifest)
    if manifest.get("filter_version") != version:
        raise ValueError(
            f"{out_paths.normalize_manifest} was written by filter_version "
            f"{manifest.get('filter_version')!r}, this code is {version!r}: "
            "re-run --normalize"
        )
    try:
        harvested_sha256 = hashlib.sha256(
            out_paths.harvested.read_bytes()
        ).hexdigest()
    except FileNotFoundError:
        raise ValueError(
            f"{out_paths.harvested} is missing: the normalize manifest refers to "
            "a harvest that is no longer on disk; re-run --harvest and --normalize"
        ) from None
    if manifest.get("input_sha256") != harvested_sha256:
        raise ValueError(
            f"{out_paths.normalize_manifest} records input_sha256 "
            f"{manifest.get('input_sha256')!r} but {out_paths.harvested} is "
            f"{harvested_sha256!r}: the harvest changed after normalize; "
            "re-run --normalize"
        )

    try:
        source_path.open("r", encoding="utf-8").close()
    except FileNotFoundError:
        raise ValueError(
            f"{source_path} is missing: run --normalize first"
        ) from None

    # The manifest promises a corpus size; check the file stage 3 is about to
    # read actually holds it. `record_count` is what stage 2 wrote, so a file
    # truncated after that (or a `--limit` run that left a stale manifest) is
    # refused here instead of being filtered into a smaller collection.
    promised = manifest.get("record_count")
    if promised is not None:
        on_disk = _count_jsonl_lines(source_path)
        if on_disk != int(promised):
            raise ValueError(
                f"{out_paths.normalize_manifest} records record_count "
                f"{promised!r} but {source_path} holds {on_disk} records: the "
                "corpus is truncated; re-run --normalize without --limit, or "
                "--fresh if the harvest changed"
            )

    # ---- Pass 0: version resolution over every line -------------------------
    latest: dict[str, int] = {}
    owner: dict[str, int] = {}
    scanned = 0
    for record in _iter_records(source_path):
        scanned += 1
        key = _version_key(record)
        if key is None:
            continue
        receipt_index = _receipt_index(record)
        if receipt_index > latest.get(key, -1):
            latest[key] = receipt_index
            owner[key] = scanned
        elif receipt_index == latest[key]:
            # A tie leaves two lines with the same stable id; `index.py` would
            # refuse the duplicate later and blame stage 1 for a stage-2 defect.
            raise ValueError(
                f"{source_path} lines {owner[key]} and {scanned} share "
                f"identifier {key!r} and receipt_index {receipt_index}: "
                "receipt_index must be unique per identifier"
            )

    # ---- write pass: decide and write both artifacts in one iteration -------
    out_paths.filtered.parent.mkdir(parents=True, exist_ok=True)
    filtered_tmp = out_paths.filtered.with_name(out_paths.filtered.name + ".tmp")
    refined_tmp = out_paths.refined.with_name(out_paths.refined.name + ".tmp")

    kept = 0
    dropped: dict[str, int] = {}
    progress = ProgressReporter(
        "filter", total=scanned, message="filter progress"
    )

    def filter_snapshot() -> tuple[int, dict[str, object]]:
        return kept + sum(dropped.values()), {
            "kept": kept,
            "dropped": dropped.copy(),
            "dropped_total": sum(dropped.values()),
        }

    with filtered_tmp.open("w", encoding="utf-8") as verdicts, refined_tmp.open(
        "w", encoding="utf-8"
    ) as refined:
        refined.write("[")
        done = 0
        for record in progress.iterate(_iter_records(source_path), filter_snapshot):
            done += 1
            reason = _filter_reason(record, latest)
            verdict = {
                "oai_identifier": str(record.get("oai_identifier") or ""),
                "receipt_index": int(record.get("receipt_index") or 0),
                "verdict": "rejected" if reason else "kept",
                "reason": reason,
                "filter_version": version,
            }
            verdicts.write(
                json.dumps(verdict, ensure_ascii=False, sort_keys=True) + "\n"
            )
            if reason is None:
                if kept:
                    refined.write(",")
                refined.write(
                    json.dumps(
                        _refined_element(record, version),
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                )
                kept += 1
            else:
                dropped[reason] = dropped.get(reason, 0) + 1
            progress.report(
                done,
                extra={
                    "kept": kept,
                    "dropped": dropped.copy(),
                    "dropped_total": sum(dropped.values()),
                },
            )
        refined.write("]")
        verdicts.flush()
        os.fsync(verdicts.fileno())
        refined.flush()
        os.fsync(refined.fileno())

    # Reconciliation before the renames: a short or long file never lands.
    dropped_total = sum(dropped.values())
    if done != scanned:
        raise RuntimeError(
            f"filter reconciliation failed for {source_path}: "
            f"{scanned} lines scanned, {done} decided"
        )
    if kept + dropped_total != scanned:
        raise RuntimeError(
            f"filter reconciliation failed: scanned={scanned}, kept={kept}, "
            f"dropped_total={dropped_total}"
        )
    refined_records, refined_version = _count_json_array(refined_tmp)
    # An empty array has no element to carry a version; that is a valid
    # all-rejected corpus, not a mismatch.
    if refined_records != kept or (refined_records and refined_version != version):
        raise RuntimeError(
            f"filter reconciliation failed for {refined_tmp}: {refined_records} "
            f"records written, {kept} kept"
        )
    filtered_lines = _count_jsonl_lines(filtered_tmp)
    if filtered_lines != scanned:
        raise RuntimeError(
            f"filter reconciliation failed for {filtered_tmp}: {filtered_lines} "
            f"verdict lines written, {scanned} scanned"
        )

    # Rename order is the crash contract: `refined.json` first, so the index
    # always reads a complete array even if the process dies between the two.
    os.replace(refined_tmp, out_paths.refined)
    durable._fsync_directory(out_paths.refined.parent)
    os.replace(filtered_tmp, out_paths.filtered)
    durable._fsync_directory(out_paths.filtered.parent)

    # Post-rename: the pair that is now on disk must reconcile, or the run
    # reports failure rather than leaving an inconsistent pair behind.
    verify_outputs(out_paths=out_paths)

    log.info(
        "filter complete",
        extra={"event": "filter_completed", "extra_data": {
            "stage": "filter",
            "scanned": scanned,
            "kept": kept,
            "dropped": dropped,
            "dropped_total": dropped_total,
            "filter_version": version,
            "filtered_out": out_paths.filtered,
            "refined_out": out_paths.refined,
        }},
    )
    return {
        "scanned": scanned,
        "kept": kept,
        "dropped": dict(dropped),
        "dropped_total": dropped_total,
        "filter_version": version,
        "input_sha256": manifest.get("input_sha256"),
    }


def filter_status(*, temp_dir: str | Path | None = None) -> dict:
    """Per-stage counts and hashes for `--status`, without running a stage."""
    out_paths = pipeline_paths(temp_dir)
    status: dict[str, object] = {"filter_version": filter_version()}

    def digest(path: Path) -> str | None:
        try:
            return hashlib.sha256(path.read_bytes()).hexdigest()
        except FileNotFoundError:
            return None

    try:
        manifest = json.loads(
            out_paths.normalize_manifest.read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        manifest = {}
    status["normalize"] = {
        "present": out_paths.normalized.exists(),
        "record_count": manifest.get("record_count"),
        "input_sha256": manifest.get("input_sha256"),
        "filter_version": manifest.get("filter_version"),
        "sha256": digest(out_paths.normalized),
    }
    filtered = out_paths.filtered
    refined = out_paths.refined
    if filtered.exists():
        filtered_lines, filtered_version = _read_verdict_header(filtered)
    else:
        filtered_lines, filtered_version = 0, None
    if refined.exists():
        try:
            refined_records, refined_version = _count_json_array(refined)
        except ValueError:
            refined_records, refined_version = 0, None
    else:
        refined_records, refined_version = 0, None
    status["filter"] = {
        "present": filtered.exists() and refined.exists(),
        "scanned": filtered_lines,
        "kept": refined_records,
        "dropped_total": filtered_lines - refined_records,
        "filtered_version": filtered_version,
        "refined_version": refined_version,
        "filtered_sha256": digest(filtered),
        "refined_sha256": digest(refined),
    }
    # Stage 4's input is `refined.json` and its output is the collection, so
    # `--status` reports the same count stage 4 will index, plus the version
    # an `--upsert` will be gated against.
    status["index"] = {
        "present": refined.exists(),
        "records": refined_records,
        "filter_version": refined_version,
        "source": str(refined),
    }
    return status
