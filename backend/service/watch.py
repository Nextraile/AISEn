"""Standalone health watcher for the API and blocked OAI syncs.

Polls `/ready` and reports state changes. The API may remain ready while an
OAI sync is blocked on a malformed source record; that separate condition is
also surfaced by `/ready` and sent to the optional webhook.

    python -m service.watch

Environment:

- `WATCH_URL`              default `http://127.0.0.1:8000/ready`
- `WATCH_INTERVAL_SECONDS` default `30`
- `WATCH_TIMEOUT_SECONDS`  default `5`
- `ALERT_WEBHOOK_URL`      optional; POSTs `{"content", "text"}` on changes
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime


def _env_seconds(name: str, default: str) -> float:
    raw = os.getenv(name, default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        raise SystemExit(f"{name}={raw!r} is not a number of seconds.") from None


WATCH_URL = os.getenv("WATCH_URL", "http://127.0.0.1:8000/ready")
INTERVAL = _env_seconds("WATCH_INTERVAL_SECONDS", "30")
TIMEOUT = _env_seconds("WATCH_TIMEOUT_SECONDS", "5")
WEBHOOK = os.getenv("ALERT_WEBHOOK_URL", "")

# `probe()` has three outcomes for the persisted failure, not two: a parsed
# failure dict, a parsed body that genuinely lacks the key (`None`, i.e. the
# blockage cleared), and a body that could not be read at all. The last one is
# not evidence of anything, so it travels as this sentinel rather than `None`.
UNKNOWN = object()


def _log(message: str) -> None:
    """Same bracketed shape as `common.log`, so `docker logs` reads alike.

    Local wall-clock time with an explicit UTC offset, matching the text
    formatter: underneath the default `TZ=Asia/Jakarta` this reads as WIB
    (`+07:00`) in the same `docker compose logs` stream as the API.

    `watch.py` deliberately imports nothing from the package: it is a liveness
    sidecar and must not pull in chromadb or the embedding model to run.
    """
    now = datetime.now().astimezone()
    offset = now.strftime("%z")
    stamp = f"{now:%Y-%m-%d %H:%M:%S}.{now.microsecond // 1000:03d} {offset[:3]}:{offset[3:]}"
    print(f"[{stamp}] [INFO] [watch]: {message}", flush=True)


def _decode_body(raw: bytes) -> dict | None:
    """Parsed JSON object, or `None` when the body is not one."""
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except (UnicodeDecodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def probe() -> tuple[bool, str, dict | object | None]:
    """Return API health, detail, and any persisted OAI sync failure.

    The third element is the failure dict, `None` when the body parsed and has
    no `oai_sync_failure` (the blockage cleared), or `UNKNOWN` when the body
    could not be read so the state is genuinely unknown.
    """
    try:
        with urllib.request.urlopen(WATCH_URL, timeout=TIMEOUT) as response:
            payload = _decode_body(response.read())
            if payload is None:
                # A non-JSON body on any status tells us nothing about the
                # persisted failure, so it must not read as "cleared".
                return (
                    response.status == 200,
                    f"status={response.status} body=non-JSON response",
                    UNKNOWN,
                )
            if response.status == 200:
                return True, f"status={response.status}", payload.get("oai_sync_failure")
            return (
                False,
                f"status={response.status}",
                payload.get("oai_sync_failure"),
            )
    except urllib.error.HTTPError as error:
        payload = _decode_body(error.read())
        if payload is None:
            return (
                False,
                f"status={error.code} body=non-JSON response",
                UNKNOWN,
            )
        return (
            False,
            f"status={error.code} body={payload}",
            payload.get("oai_sync_failure"),
        )
    except Exception as error:  # noqa: BLE001 - unreachable/timeout all mean unhealthy
        return False, f"error={type(error).__name__}: {error}", UNKNOWN


def notify(message: str) -> None:
    if not WEBHOOK:
        return
    payload = json.dumps({"content": message, "text": message}).encode("utf-8")
    request = urllib.request.Request(
        WEBHOOK,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(request, timeout=TIMEOUT).read()
    except Exception as error:  # noqa: BLE001 - a failed alert must not stop the loop
        _log(f"webhook failed     error={type(error).__name__}: {error}")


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
        # `app.py` synthesises this dict when the marker file exists but cannot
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
        notify(message)
    elif previous_signature is not None:
        message = "AISEn OAI sync blockage has cleared after a successful sync."
        _log("OAI sync blockage cleared")
        notify(message)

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
            notify(message)
            previous_health = healthy

        previous_failure = _observe_sync_failure(
            sync_failure,
            previous_failure,
        )


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(0)
