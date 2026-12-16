"""The streaming normalize stage and the embedding-window measurement it reads."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path

from common.model_window import model_windows

from ..filter.version import filter_version
from ..reporting import ProgressReporter
from ..support import durable
from ..support.paths import pipeline_paths
from . import rules
from .rules import (
    KEYWORD_AUDIT_MAX_WORDS,
    KEYWORD_STRIP_ENABLED,
    NORMALIZATION_VERSION,
)

log = logging.getLogger("aisen.ingest")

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
            normalized = rules._normalize_record(record, version)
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
