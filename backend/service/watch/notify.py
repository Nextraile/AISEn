"""Webhook alert delivery and log line rendering."""

from __future__ import annotations

import datetime
import json
import urllib.request

from .probe import TIMEOUT, WEBHOOK


def _log(message: str) -> None:
    """Same bracketed shape as `common.log`, so `docker logs` reads alike.

    Local wall-clock time with an explicit UTC offset, matching the text
    formatter: underneath the default `TZ=Asia/Jakarta` this reads as WIB
    (`+07:00`) in the same `docker compose logs` stream as the API.

    `watch` deliberately imports nothing from the package: it is a liveness
    sidecar and must not pull in chromadb or the embedding model to run.
    """
    now = datetime.datetime.now().astimezone()
    offset = now.strftime("%z")
    stamp = f"{now:%Y-%m-%d %H:%M:%S}.{now.microsecond // 1000:03d} {offset[:3]}:{offset[3:]}"
    print(f"[{stamp}] [INFO] [watch]: {message}", flush=True)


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
