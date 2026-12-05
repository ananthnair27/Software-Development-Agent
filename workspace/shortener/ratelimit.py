"""Per-client token-bucket rate limiter: in-process, thread-safe, bounded memory."""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict
from typing import Callable


class TokenBucketLimiter:
    def __init__(self, capacity: int, per_seconds: float = 60.0, max_clients: int = 10_000,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if capacity <= 0 or per_seconds <= 0:
            raise ValueError("capacity and per_seconds must be positive")
        self.capacity = capacity
        self.refill_per_second = capacity / per_seconds
        self.max_clients = max_clients
        self.clock = clock
        self._buckets: "OrderedDict[str, tuple[float, float]]" = OrderedDict()
        self._lock = threading.Lock()

    def allow(self, key: str) -> tuple[bool, int]:
        """Consume one token for `key`. Returns (allowed, retry_after_seconds)."""
        with self._lock:
            now = self.clock()
            tokens, last = self._buckets.pop(key, (float(self.capacity), now))
            tokens = min(float(self.capacity), tokens + (now - last) * self.refill_per_second)
            if tokens >= 1.0:
                tokens -= 1.0
                allowed, retry_after = True, 0
            else:
                allowed = False
                retry_after = max(1, math.ceil((1.0 - tokens) / self.refill_per_second))
            self._buckets[key] = (tokens, now)          # most recently used at the end
            while len(self._buckets) > self.max_clients:  # bounded memory (LRU eviction)
                self._buckets.popitem(last=False)
            return allowed, retry_after
