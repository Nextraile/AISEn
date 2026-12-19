"""Run bookkeeping the serving API reads under `TEMP_DIR`.

The paths are named once in `common/bookkeeping.py`, which both images copy;
the serving image ships no `ingestion/` package, so the names cannot be
imported from there. The `api` service bind-mounts all of `../data`, so its
`TEMP_DIR` and the CLI's resolve to the same directory.
"""

import json
from pathlib import Path

from common.bookkeeping import history_path, sync_failure_path
from common.config import SETTINGS
from common.log import configure_logging

log = configure_logging("aisen.search")

BOOKKEEPING_DIR = Path(SETTINGS.temp_dir)
HISTORY_PATH = history_path(BOOKKEEPING_DIR)
OAI_SYNC_FAILURE_PATH = sync_failure_path(BOOKKEEPING_DIR)


def resolve_paths() -> tuple[Path, Path, Path]:
    """The bookkeeping paths for the current `common.config.SETTINGS`.

    `SETTINGS` is bound at import in this module and in `common/bookkeeping`,
    so a reload of `common.config` alone leaves both stale. Reading the module
    attribute here lets `main` follow a reloaded settings object.
    """
    from common import config as config_module

    base = Path(config_module.SETTINGS.temp_dir)
    return base, history_path(base), sync_failure_path(base)


def _last_ingest(history: Path | None = None) -> dict | None:
    """The most recent successful ingestion run, or None if none is recorded.

    `history` defaults to the module's `HISTORY_PATH`; `main` passes its own
    re-exported name so a patch there is honoured and a reload still follows
    the current `TEMP_DIR`.

    `data/history.json` is append-only JSONL (one entry per successful run), so
    the answer is the last parseable line. The container mounts `./data`, so
    this is the same file `ingestion/reporting.py` wrote on the host. A missing
    file just means "no ingest recorded yet", and a torn final line from an
    interrupted append is skipped rather than reported as data.
    """
    path = HISTORY_PATH if history is None else history
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            return json.loads(line)
        except ValueError:
            continue
    return None


def _last_oai_sync_failure(marker: Path | None = None) -> dict | None:
    """The latest blocked OAI record, if a sync is waiting for operator action.

    This sidecar is separate from successful-run history: a blocked sync does
    not make the search index unready, but it must be visible to the watcher.
    """
    path = OAI_SYNC_FAILURE_PATH if marker is None else marker
    try:
        failure = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        log.warning(
            "OAI sync failure marker unreadable",
            extra={"event": "service_oai_sync_failure_marker_unreadable", "extra_data": {
                "error_type": type(error).__name__,
            }},
        )
        return {
            "status": "unknown",
            "kind": "oai_record",
            "error": "Could not read OAI sync failure marker",
        }
    return failure if isinstance(failure, dict) else {
        "status": "unknown",
        "kind": "oai_record",
        "error": "OAI sync failure marker is not a JSON object",
    }
