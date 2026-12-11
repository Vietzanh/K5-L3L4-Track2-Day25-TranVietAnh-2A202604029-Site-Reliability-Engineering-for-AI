"""Gateway reliability policy (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. Each value in CONFIG is justified in REPORT.md.
Standard library only.
"""
from __future__ import annotations

import random
import threading
import time

CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # smaller model: degrade instead of failing
    "max_attempts": 2,               # 1 try + 1 retry per model, bounds amplification
    "request_timeout_s": 2.0,        # no byte for 2 s: the TTFT SLO is already lost
    "max_inflight": 12,              # 6 being decoded + 6 queued (~0.4 s of queue)
    "tenant_rate_per_s": 9.5,        # ~60% of main-large capacity (~16 req/s)
    "tenant_burst": 12,              # absorbs Poisson bursts of a normal 8 req/s tenant
    "breaker_failure_threshold": 5,  # 5 in a row: 0.03% by chance at a 20% error rate
    "breaker_reset_s": 2.0,          # one probe every 2 s while the model is down
}

# Retry backoff: sleep = U(0, min(cap, base * 2^(attempt-1)))
BACKOFF_BASE_S = 0.1
BACKOFF_CAP_S = 0.3

# Latency-based shedding: start before the 800 ms SLO is broken.
SOFT_P95_TTFT_MS = 700.0
SOFT_INFLIGHT = 9


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    Exponential backoff with full jitter, so that clients that failed together
    do not come back together. A server-sent `retry-after` wins over our own
    guess; the jitter on top avoids every client waking at the same instant.
    """
    ceiling = min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2 ** (attempt - 1))
    jitter = rng.uniform(0.0, ceiling)
    if retry_after_s is not None:
        return retry_after_s + jitter
    return jitter


def is_retryable(status: int) -> bool:
    """Retry only faults that are likely to be gone a moment later.

    502/503 are transient. 4xx will fail again however often we ask. 429 is
    not retried: the provider's retry-after is >= 1 s, which is longer than the
    whole 800 ms TTFT target. 504 is not retried on the same model: we already
    waited request_timeout_s, so go straight to the fallback model.
    """
    return status in (502, 503)


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """closed -> open after N consecutive failures -> half-open after `reset_s`
    (one probe) -> closed on success / open again on failure."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self._failures = 0
        self._since = 0.0            # when we entered open, or sent the last probe
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            if self.state == "closed":
                return True
            # open: wait reset_s, then let one probe through. half-open: a probe
            # is already out; only send another if it never reported back.
            if now() - self._since < self.reset_s:
                return False
            self.state = "half-open"
            self._since = now()
            return True

    def record(self, success: bool) -> None:
        with self._lock:
            if self.state == "open":
                return               # late result of a call sent before opening
            if success:
                self.state = "closed"
                self._failures = 0
                return
            self._failures += 1
            if self.state == "half-open" or self._failures >= self.failure_threshold:
                self.state = "open"
                self._since = now()


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Requests-per-second limit for one tenant: refills `rate_per_s` tokens per
    second up to `burst`; each request takes one."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.lock = threading.Lock()
        self._tokens = float(burst)
        self._last = now()

    def allow(self) -> bool:
        with self.lock:              # refill + take must be one atomic step
            t = now()
            self._tokens = min(self.burst, self._tokens + (t - self._last) * self.rate_per_s)
            self._last = t
            if self._tokens < 1.0:
                return False
            self._tokens -= 1.0
            return True


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Answer 503 now instead of queueing a request that will miss the SLO.

    The latency signal only counts while a queue exists (inflight above the
    decode slots). p95 is refreshed by completed requests only, so shedding on
    latency alone would reject everything, freeze the p95 and never recover.
    """
    if inflight >= CONFIG["max_inflight"]:
        return True
    return (recent_p95_ttft_ms is not None
            and recent_p95_ttft_ms > SOFT_P95_TTFT_MS
            and inflight >= SOFT_INFLIGHT)


def now() -> float:
    return time.monotonic()
