"""Throttling and delivery-repeat visibility.

Two things are being asserted, and they are different in kind.

The limiter itself is tested in isolation with tight limits, because the property
that matters — the window resets, the count is per client, an unknown zone fails
open — is arithmetic and does not need HTTP.

The middleware is tested through the real app with the limiter swapped for a tiny
one. What that proves is the wiring: that the zone classification matches the
routes as mounted, that a 429 carries `Retry-After`, and above all that liveness
probes are exempt. A limiter that can throttle `/healthz` will eventually take a
service out of rotation during exactly the traffic spike it was added to survive.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from arc.ratelimit import Limit, RateLimiter, from_config

TOKEN = "test_admin_token_do_not_reuse"
WEBHOOK_SECRET = "test_webhook_secret"


# -- the limiter, in isolation -------------------------------------------------
def test_requests_are_allowed_up_to_the_limit_then_refused():
    limiter = RateLimiter(limits={"admin": Limit(requests=3, window_seconds=60)})
    verdicts = [limiter.check("admin", "1.2.3.4", now=100.0) for _ in range(4)]
    assert [v.allowed for v in verdicts] == [True, True, True, False]
    assert verdicts[2].remaining == 0
    assert verdicts[3].retry_after_seconds >= 1
    assert verdicts[3].limit == 3


def test_the_window_resets_and_the_client_is_allowed_again():
    limiter = RateLimiter(limits={"admin": Limit(requests=2, window_seconds=60)})
    assert limiter.check("admin", "a", now=0.0).allowed
    assert limiter.check("admin", "a", now=1.0).allowed
    assert not limiter.check("admin", "a", now=2.0).allowed
    assert limiter.check("admin", "a", now=61.0).allowed, "window should have rolled over"


def test_the_count_is_per_client_not_global():
    """One noisy caller must not throttle everyone else."""
    limiter = RateLimiter(limits={"admin": Limit(requests=1, window_seconds=60)})
    assert limiter.check("admin", "noisy", now=0.0).allowed
    assert not limiter.check("admin", "noisy", now=0.1).allowed
    assert limiter.check("admin", "quiet", now=0.2).allowed, "separate bucket"


def test_the_count_is_per_zone_not_shared():
    """Webhook volume must not consume the operator's admin budget."""
    limiter = RateLimiter(
        limits={
            "admin": Limit(requests=1, window_seconds=60),
            "webhook": Limit(requests=1, window_seconds=60),
        }
    )
    assert limiter.check("webhook", "same-ip", now=0.0).allowed
    assert not limiter.check("webhook", "same-ip", now=0.1).allowed
    assert limiter.check("admin", "same-ip", now=0.2).allowed


def test_an_unregistered_zone_fails_open():
    """A typo in a zone name must not silently take an endpoint offline."""
    limiter = RateLimiter(limits={"admin": Limit(requests=1)})
    for _ in range(50):
        assert limiter.check("typo", "1.2.3.4").allowed


def test_expired_windows_are_swept_so_the_dict_cannot_grow_without_bound():
    limiter = RateLimiter(limits={"admin": Limit(requests=5, window_seconds=1)})
    for i in range(200):
        limiter.check("admin", f"client-{i}", now=float(i))
    # Sweeping runs at most once a minute; step past that and force one.
    limiter.check("admin", "final", now=100_000.0)
    assert len(limiter.snapshot()) < 200, "stale per-client windows should be dropped"


def test_limits_come_from_config_and_have_sane_defaults():
    default = from_config(None)
    assert default.limits["webhook"].requests == 3000
    assert default.limits["admin"].requests == 600

    configured = from_config({"rate_limits": {"admin": {"requests": 7, "window_seconds": 30}}})
    assert configured.limits["admin"] == Limit(requests=7, window_seconds=30)
    assert configured.limits["webhook"].requests == 3000, "unspecified zone keeps its default"


@pytest.mark.parametrize("bad", [0, -1])
def test_a_nonsense_limit_is_rejected_at_construction(bad):
    with pytest.raises(ValueError):
        Limit(requests=bad)


# -- the middleware, wired into the real app ----------------------------------
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ARC_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("ARC_ADMIN_TOKEN", TOKEN)
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.delenv("RAZORPAY_KEY_ID", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)

    import arc.api as api

    with TestClient(api.app) as c:
        api.STATE.limiter = RateLimiter(
            limits={"admin": Limit(requests=2, window_seconds=60),
                    "webhook": Limit(requests=2, window_seconds=60)}
        )
        yield c


def auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


def test_the_admin_surface_returns_429_with_retry_after(client):
    assert client.get("/admin/summary", headers=auth()).status_code == 200
    assert client.get("/admin/summary", headers=auth()).status_code == 200
    third = client.get("/admin/summary", headers=auth())
    assert third.status_code == 429
    assert int(third.headers["Retry-After"]) >= 1
    assert third.json()["limit_per_minute"] == 2


def test_throttling_applies_before_authentication(client):
    """An unauthenticated flood must be cheap to refuse.

    If the limiter ran after auth, an attacker without a token could still make
    the service do the work of rejecting every request.
    """
    for _ in range(2):
        assert client.get("/admin/summary").status_code == 401
    assert client.get("/admin/summary").status_code == 429


def test_liveness_and_readiness_are_never_throttled(client):
    """The limiter must not be able to cause the outage it exists to prevent."""
    for _ in range(25):
        assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code in (200, 503)


def test_the_console_is_not_throttled(client):
    for _ in range(10):
        assert client.get("/").status_code == 200


def test_throttled_requests_are_counted_for_metrics(client):
    for _ in range(4):
        client.get("/admin/summary", headers=auth())
    import arc.api as api

    assert api.STATE.counters.get("throttled_admin", 0) >= 1


def test_x_forwarded_for_gives_each_upstream_client_its_own_bucket(client):
    """Behind a proxy, every request would otherwise share one bucket."""
    a = {"X-Forwarded-For": "203.0.113.1", **auth()}
    b = {"X-Forwarded-For": "203.0.113.2", **auth()}
    assert client.get("/admin/summary", headers=a).status_code == 200
    assert client.get("/admin/summary", headers=a).status_code == 200
    assert client.get("/admin/summary", headers=a).status_code == 429
    assert client.get("/admin/summary", headers=b).status_code == 200, "different client"


# -- repeat deliveries are visible, not silently absorbed ---------------------
def signed(body: dict) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(body).encode()
    signature = hmac.new(WEBHOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return raw, {"X-Razorpay-Signature": signature, "Content-Type": "application/json"}


def a_webhook(event_id: str) -> dict:
    ts = int(datetime.now(timezone.utc).timestamp())
    return {
        "entity": "event",
        "account_id": "acc_TEST",
        "event": "payment.failed",
        "contains": ["payment"],
        "created_at": ts,
        "payload": {
            "payment": {
                "entity": {
                    "id": event_id,
                    "entity": "payment",
                    "amount": 250_000,
                    "currency": "INR",
                    "status": "failed",
                    "method": "card",
                    "customer_id": "cust_rl_1",
                    "created_at": ts,
                    "card": {"last4": "1111", "network": "Visa", "type": "debit",
                             "issuer": "HDFC", "international": False},
                    "error": {
                        "code": "BAD_REQUEST_ERROR",
                        "description": "Insufficient funds",
                        "source": "customer",
                        "step": "payment_authorization",
                        "reason": "insufficient_funds",
                    },
                }
            }
        },
    }


def test_a_repeated_delivery_is_recorded_separately_from_a_first_one(client):
    """Replay is already harmless; the gap was that it was invisible."""
    raw, headers = signed(a_webhook("pay_replay_seen"))
    headers["X-Razorpay-Event-Id"] = "evt_replay_1"

    client.post("/webhooks/razorpay", content=raw, headers=headers)
    client.post("/webhooks/razorpay", content=raw, headers=headers)

    import arc.api as api

    assert api.STATE.counters.get("webhook_repeat_delivery", 0) == 1
    kinds = [r["kind"] for r in client.get("/admin/audit?limit=50", headers=auth()).json()["rows"]]
    assert "webhook_repeat_delivery" in kinds


def test_delivery_tracking_is_bounded(client):
    """A long-lived process must not accumulate every event id it has ever seen."""
    import arc.api as api

    for i in range(12_050):
        api.STATE.note_delivery(f"evt_{i}")
    assert len(api.STATE.seen_event_ids) <= 10_000


def test_a_delivery_without_an_event_id_header_is_not_counted_as_a_repeat(client):
    import arc.api as api

    assert api.STATE.note_delivery(None) == 0
    assert api.STATE.note_delivery("") == 0
