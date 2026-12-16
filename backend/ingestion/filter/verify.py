"""Reconciliation of the two stage-3 outputs: `filtered.jsonl` and `refined.json`."""

from __future__ import annotations

import json
from pathlib import Path

from ..support.paths import pipeline_paths
from .version import filter_version

# The `_index_payload` metadata keys a `refined.json` element must carry, so
# stage 4 can rebuild the Chroma metadata without re-deriving it.
REFINED_METADATA_KEYS = (
    "title", "creators", "url", "description", "date", "oai_identifier",
    "oai_datestamp",
)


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
