"""In-process sliding-window rate limiter, keyed by client IP.

Stdlib only. One deque of hit timestamps per key, per limiter instance; a
slot frees after `window` seconds. `limit <= 0` disables the limiter.

The key map is bounded only by `max_keys`: a new key at capacity evicts the
least-recently-used entry (every `check` marks its key most-recent). Entries
stay in the map until evicted; expired hits are pruned from a key's deque on
its next `check`. Eviction, pruning and insertion happen under the same lock.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque


class SlidingWindowLimiter:
    def __init__(
        self, limit: int, window: float = 60.0, max_keys: int = 10000
    ) -> None:
        self.limit = limit
        self.window = window
        self.max_keys = max_keys
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def check(self, key: str, now: float | None = None) -> tuple[bool, int | None]:
        """Return (allowed, retry_after_seconds).

        Records the hit when allowed. When refused, `retry_after_seconds` is
        the whole number of seconds until the oldest hit leaves the window.
        """
        if self.limit <= 0:
            return True, None
        now = time.monotonic() if now is None else now
        with self._lock:
            hits = self._hits.get(key)
            if hits is None:
                if self.max_keys > 0 and len(self._hits) >= self.max_keys:
                    self._hits.popitem(last=False)
                hits = self._hits[key] = deque()
            self._hits.move_to_end(key)
            cutoff = now - self.window
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= self.limit:
                wait = hits[0] + self.window - now
                return False, max(1, int(wait) + 1)
            hits.append(now)
            return True, None

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
