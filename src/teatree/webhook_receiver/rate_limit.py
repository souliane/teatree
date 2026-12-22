"""A per-forge token bucket over signed deliveries, so a retry storm costs a bounded number of stored rows.

In memory and per process: a storm is transient, and a counter in the database would itself write per request.
"""

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache

from teatree.webhook_receiver.config import RATE_CAPACITY, RATE_REFILL_PER_SECOND


@dataclass(slots=True)
class _Bucket:
    tokens: float
    last: float


@dataclass
class WebhookRateLimiter:
    capacity: int = RATE_CAPACITY
    refill_per_second: float = RATE_REFILL_PER_SECOND
    now: Callable[[], float] = time.monotonic
    _buckets: dict[str, _Bucket] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def allow(self, forge: str) -> bool:
        moment = self.now()
        with self._lock:
            bucket = self._buckets.setdefault(forge, _Bucket(float(self.capacity), moment))
            bucket.tokens = min(float(self.capacity), bucket.tokens + (moment - bucket.last) * self.refill_per_second)
            bucket.last = moment
            if bucket.tokens < 1.0:
                return False
            bucket.tokens -= 1.0
            return True


@cache
def webhook_rate_limiter() -> WebhookRateLimiter:
    return WebhookRateLimiter()
