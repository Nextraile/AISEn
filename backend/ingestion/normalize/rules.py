"""The six-step fixed-point text rules, keyword policy, and record shape."""

from __future__ import annotations

import html
import logging
import re

from ..harvest.records import _as_list, _first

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

_KEYWORD_MARKER = re.compile(r"Kata kunci\s*:|Keywords\s*:", re.IGNORECASE)
_AVAILABILITY_MARKER = re.compile(r"NO KETERSEDIAAN", re.IGNORECASE)
_EDGE_PUNCTUATION = ".,-():"
_BYLINE_SEPARATORS = (" - ", ": ")
_CODE_TOKEN = re.compile(r"^[A-Z]{1,3}\d+$")
_OPEN_TO_CLOSE = {'"': '"', "\u201c": "\u201d", "(": ")", "[": "]"}

# Step names, in execution order. `steps_fired` records these.
_STEP_HTML = "html_unescape"
_STEP_AVAILABILITY = "availability"
_STEP_KEYWORD = "keyword"
_STEP_TITLE = "title"
_STEP_WHITESPACE = "whitespace"
_STEP_EDGE = "edge_punctuation"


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
            from .stage import _token_count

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
    from .stage import _embedding_window_tokens, _token_count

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
