"""Ready endpoint probe and its configuration."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request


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
