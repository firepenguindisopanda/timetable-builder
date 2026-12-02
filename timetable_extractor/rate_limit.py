"""
A sliding-window request limiter, in process.

Probing the live site on 2 Dec 2026 found nothing rate-limited: `POST
/extract` would run the extractor on as many PDFs as anyone sent, and the
admin key could be guessed through `/admin/verify` as fast as a script could
ask. This is the smallest thing that stops both without a new dependency.

In process, so each worker counts on its own and a restart forgets: enough
to blunt a flood or a guessing script against one small deployment, not a
substitute for limits at the edge if the site ever runs many workers.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from typing import Callable


class SlidingWindow:
    """At most `limit` hits per key in any `seconds`-long stretch."""

    def __init__(self, limit: int, seconds: float, clock: Callable[[], float] = time.monotonic):
        self.limit = limit
        self.seconds = seconds
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._pruned_at = clock()

    def _recent(self, key: str, now: float) -> deque[float]:
        hits = self._hits.get(key)
        if hits is None:
            return deque()
        while hits and now - hits[0] >= self.seconds:
            hits.popleft()
        return hits

    def _prune(self, now: float) -> None:
        """Forget keys idle for a whole window, at most once a window."""
        if now - self._pruned_at < self.seconds:
            return
        self._pruned_at = now
        for key in [k for k, hits in self._hits.items() if not hits or now - hits[-1] >= self.seconds]:
            del self._hits[key]

    def hit(self, key: str) -> bool:
        """Count a hit and say whether it is allowed. A refused hit is not counted."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            hits = self._recent(key, now)
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            self._hits[key] = hits
            return True

    def full(self, key: str) -> bool:
        """Whether the next hit would be refused, without counting one."""
        with self._lock:
            return len(self._recent(key, self._clock())) >= self.limit

    def retry_after(self, key: str) -> int:
        """Whole seconds until a hit would be allowed again; 0 if it would be now."""
        with self._lock:
            now = self._clock()
            hits = self._recent(key, now)
            if len(hits) < self.limit:
                return 0
            if not hits:
                return math.ceil(self.seconds)
            return max(1, math.ceil(self.seconds - (now - hits[0])))

    def tracked(self) -> int:
        """Keys currently held, for tests and the ops view."""
        with self._lock:
            return len(self._hits)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
