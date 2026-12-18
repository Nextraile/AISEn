"""Polling loop and sync-failure transition tracking."""

from __future__ import annotations

import json
import time

from . import notify as notify_module
from .probe import INTERVAL, UNKNOWN, WATCH_URL, probe
from .notify import _log


def _failure_signature(failure: dict | None) -> str | None:
    """Ignore timestamp-only rewrites so one unresolved record alerts once."""
    if not failure:
        return None
    stable_fields = {
        "kind": failure.get("kind"),
        "error_type": failure.get("error_type"),
        "error": failure.get("error"),
        "status": failure.get("status"),
    }
    return json.dumps(stable_fields, sort_keys=True, ensure_ascii=False)


def _observe_sync_failure(
    failure: dict | object | None,
    previous_signature: str | None,
) -> str | None:
    """Alert when a blocked OAI record appears/changes, and when it clears."""
    if failure is UNKNOWN:
        # The body could not be read, so nothing has been learned either way:
        # keep the last known signature and stay quiet.
        return previous_signature

    if isinstance(failure, dict) and failure.get("status") == "unknown":
        # `service/main.py` synthesises this dict when the marker file exists but cannot
        # be read or parsed, and its `error` carries whichever underlying
        # `OSError` text occurred. That is absence of information, not an
        # observation of a blockage, and the varying text would otherwise read
        # as a fresh blocked record (and later as its clearing). Treat it like
        # the `UNKNOWN` sentinel above.
        return previous_signature

    signature = _failure_signature(failure)
    if signature == previous_signature:
        return previous_signature

    if signature is not None:
        error = str(failure.get("error") or failure.get("status") or "unknown")
        message = (
            "AISEn OAI sync is BLOCKED by a malformed source record. "
            f"Fix the OAI record/source and rerun --sync: {error}"
        )
        _log(f"OAI SYNC BLOCKED  {error}")
        notify_module.notify(message)
    elif previous_signature is not None:
        message = "AISEn OAI sync blockage has cleared after a successful sync."
        _log("OAI sync blockage cleared")
        notify_module.notify(message)

    return signature


def main() -> int:
    _log(f"watching           url={WATCH_URL} interval={INTERVAL:g}s")

    healthy, detail, sync_failure = probe()
    previous_health = healthy
    _log(f"initial state      health={'healthy' if healthy else 'UNHEALTHY'} {detail}")
    previous_failure = _observe_sync_failure(sync_failure, None)

    while True:
        time.sleep(INTERVAL)
        healthy, detail, sync_failure = probe()

        if healthy != previous_health:
            if healthy:
                message = f"AISEn API is healthy again ({WATCH_URL})"
            else:
                message = f"AISEn API is UNHEALTHY ({WATCH_URL}): {detail}"

            _log(
                f"state change       from={'healthy' if previous_health else 'UNHEALTHY'} "
                f"to={'healthy' if healthy else 'UNHEALTHY'} {detail}"
            )
            notify_module.notify(message)
            previous_health = healthy

        previous_failure = _observe_sync_failure(
            sync_failure,
            previous_failure,
        )
