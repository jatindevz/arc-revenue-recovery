"""Per-client request throttling for the HTTP surface.

Why this exists at all, given that ARC is a single-node service behind a token:
the two authenticated surfaces have very different abuse profiles, and neither is
protected by the credential alone.

``/webhooks/razorpay`` is internet-facing by necessity. A signed replay is already
neutralised by the derived idempotency key and its unique index, so an attacker
cannot cause a second action — but they can still cause unbounded *work*, because
every delivery is parsed, diagnosed, scored and written to the audit chain before
the duplicate is recognised. Cost asymmetry is the vulnerability, not correctness.

``/admin/*`` holds a single static bearer token. If that token leaks, a limiter is
the only thing between the leak and someone enumerating every customer record at
line rate. It does not replace rotation, and it is not pretending to.

Design choices worth stating:

* **Fixed window, not token bucket.** A bucket is smoother and would be the right
  answer for a shared gateway. Here the traffic is one merchant's webhook stream,
  the limits are set well above expected volume, and a fixed window is a dozen
  lines that anyone can verify by reading. Smoothness is not the property being
  bought.
* **In-process state.** The store is already single-writer SQLite; a distributed
  limiter would be a lie about the deployment topology. If ARC is ever run
  multi-node this must move to shared state, and the docstring should stop
  claiming otherwise.
* **Liveness probes are exempt.** A load balancer cannot present a credential and
  polls at a fixed high rate. Throttling ``/healthz`` would mean a traffic spike
  gets the service marked unhealthy and removed from rotation — the limiter
  causing the outage it exists to prevent.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Limit:
    """Maximum ``requests`` per ``window_seconds`` for one zone."""

    requests: int
    window_seconds: int = 60

    def __post_init__(self) -> None:
        if self.requests < 1:
            raise ValueError("requests must be >= 1")
        if self.window_seconds < 1:
            raise ValueError("window_seconds must be >= 1")


@dataclass(frozen=True, slots=True)
class Verdict:
    allowed: bool
    remaining: int
    retry_after_seconds: int
    limit: int


@dataclass
class RateLimiter:
    """Fixed-window counters keyed by ``(zone, client)``.

    Thread-safe because the batch runner and the request handlers share a
    process, and uvicorn serves sync endpoints on a worker thread pool.
    """

    limits: dict[str, Limit]
    _counts: dict[tuple[str, str], tuple[float, int]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _last_sweep: float = 0.0

    def check(self, zone: str, client: str, *, now: float | None = None) -> Verdict:
        """Record one request and say whether it is permitted.

        An unknown zone is unlimited rather than blocked. Failing open here is
        deliberate: a typo in a zone name should not silently take an endpoint
        offline, and every zone that matters is registered explicitly at startup.
        """
        limit = self.limits.get(zone)
        if limit is None:
            return Verdict(True, -1, 0, -1)

        t = time.monotonic() if now is None else now
        key = (zone, client)
        with self._lock:
            self._sweep(t)
            started, count = self._counts.get(key, (t, 0))
            if t - started >= limit.window_seconds:
                started, count = t, 0
            count += 1
            self._counts[key] = (started, count)

        if count > limit.requests:
            retry_after = max(1, int(limit.window_seconds - (t - started)) + 1)
            return Verdict(False, 0, retry_after, limit.requests)
        return Verdict(True, limit.requests - count, 0, limit.requests)

    def _sweep(self, now: float) -> None:
        """Drop expired windows so a rotating source of client keys cannot grow
        the dict without bound. Called under the lock, at most once a minute."""
        if now - self._last_sweep < 60:
            return
        self._last_sweep = now
        stale = [
            key
            for key, (started, _) in self._counts.items()
            if now - started >= self.limits[key[0]].window_seconds * 2
        ]
        for key in stale:
            del self._counts[key]

    def snapshot(self) -> dict[str, int]:
        """Current in-window counts, for /metrics and for tests."""
        with self._lock:
            return {f"{zone}:{client}": count for (zone, client), (_, count) in self._counts.items()}


def from_config(service_config: dict[str, object] | None) -> RateLimiter:
    """Build a limiter from the ``service.rate_limits`` block of policy.yaml.

    Defaults are deliberately far above one merchant's real webhook volume. A
    limiter that trips during normal operation trains operators to disable it.
    """
    cfg = service_config or {}
    raw = cfg.get("rate_limits") if isinstance(cfg, dict) else None
    values = raw if isinstance(raw, dict) else {}

    def limit_for(zone: str, default_requests: int) -> Limit:
        spec = values.get(zone)
        if isinstance(spec, dict):
            return Limit(
                requests=int(spec.get("requests", default_requests)),
                window_seconds=int(spec.get("window_seconds", 60)),
            )
        return Limit(requests=default_requests)

    return RateLimiter(
        limits={
            "webhook": limit_for("webhook", 3000),
            "admin": limit_for("admin", 600),
        }
    )
