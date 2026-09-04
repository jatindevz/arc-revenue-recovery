"""The Razorpay test-mode adapter, against a fake transport.

Every case here was found by running the adapter against Razorpay's real test API
for the first time. Before that it had never made a call, so these were latent.

No test in this file touches the network. The point is not to re-verify that HTTP
works; it is to pin the interpretation of the specific responses Razorpay actually
returned, so a future change cannot quietly reintroduce either bug.
"""

from __future__ import annotations

import pytest

from arc.config import LiveKeyRefused
from arc.execute.gateway import MockGateway, RazorpayTestGateway, build_gateway


class FakeResponse:
    def __init__(self, status_code: int, payload=None, text: str = "", headers=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


@pytest.fixture
def gateway():
    g = RazorpayTestGateway(key_id="rzp_test_FAKE000000000", key_secret="fake_secret")
    # The pacing is real and measured in seconds. Scale it to milliseconds so the
    # adaptive behaviour is still observable but the suite does not pay for it.
    g.MIN_INTERVAL_SECONDS = 0.001
    g.MAX_INTERVAL_SECONDS = 0.008
    g._interval = 0.001
    return g


def patch_post(monkeypatch, responses):
    """Serve a scripted list of responses and record the request bodies."""
    sent: list[dict] = []
    queue = list(responses)

    def fake_post(url, json=None, auth=None, timeout=None, headers=None):
        sent.append({"url": url, "body": json, "headers": headers or {}})
        return queue.pop(0) if queue else FakeResponse(500, text="ran out of scripted responses")

    import httpx

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr("arc.execute.gateway.RazorpayTestGateway._sleep", lambda *a, **k: None)
    return sent


# -- the live-key guard --------------------------------------------------------
def test_a_live_key_cannot_construct_the_adapter():
    """Second line of defence. Startup checks the key too, but a caller that
    bypasses startup must still not get a working live client."""
    with pytest.raises(LiveKeyRefused):
        RazorpayTestGateway(key_id="rzp_live_EXAMPLEONLY000", key_secret="x")


def test_no_live_gateway_class_exists():
    import arc.execute.gateway as module

    gateway_classes = [n for n in dir(module) if n.endswith("Gateway")]
    assert "RazorpayLiveGateway" not in gateway_classes
    assert not any("live" in n.lower() for n in gateway_classes)


# -- a reference_id collision is idempotency working, not a failed recovery ----
def test_a_duplicate_reference_is_reported_as_already_sent(monkeypatch, gateway):
    """Razorpay's exact response, observed on a re-run of the same batch.

    Recording this as a failure told the operator the customer was never
    contacted, when a link had in fact already been created for them.
    """
    patch_post(monkeypatch, [FakeResponse(400, {"error": {
        "code": "BAD_REQUEST_ERROR",
        "description": "payment link with given reference_id: arc_pay_x already exists."
                       " Please create a payment link with a different reference_id",
    }})])
    result = gateway.retry_payment(
        payment_id="pay_x", amount_paise=250000, idempotency_key="arc_key_1", context={}
    )
    assert result.ok is True
    assert result.provider_ref == "razorpay:duplicate_reference"
    assert "already exists" in result.detail


def test_the_reference_id_is_unique_per_attempt_not_per_payment(monkeypatch, gateway):
    """The cause of the collision: a payment id is stable across attempts, so the
    second attempt on the same failure reused a reference Razorpay already held."""
    sent = patch_post(
        monkeypatch,
        [FakeResponse(200, {"short_url": "https://rzp.io/a"}),
         FakeResponse(200, {"short_url": "https://rzp.io/b"})],
    )
    gateway.retry_payment(payment_id="pay_same", amount_paise=1000,
                          idempotency_key="arc_attempt_1", context={})
    gateway.retry_payment(payment_id="pay_same", amount_paise=1000,
                          idempotency_key="arc_attempt_2", context={})

    references = [s["body"]["reference_id"] for s in sent]
    assert references[0] != references[1], "same payment, different attempts, same reference"
    assert references == ["arc_attempt_1", "arc_attempt_2"]


# -- throttling and transient failures are retried, declines are not -----------
@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_throttling_and_server_errors_are_retried(monkeypatch, gateway, status):
    """Razorpay returned "Too many requests" on a 40-event batch. There was no
    backoff, so those recovery attempts were simply lost."""
    sent = patch_post(monkeypatch, [
        FakeResponse(status, text="slow down"),
        FakeResponse(200, {"short_url": "https://rzp.io/ok"}),
    ])
    result = gateway.create_payment_link(
        amount_paise=1000, reference="r", idempotency_key="k", context={}
    )
    assert result.ok is True
    assert result.provider_ref == "https://rzp.io/ok"
    assert len(sent) == 2, "should have retried once"


def test_a_retry_after_header_is_honoured(monkeypatch, gateway):
    slept: list = []
    patch_post(monkeypatch, [
        FakeResponse(429, text="slow down", headers={"Retry-After": "2"}),
        FakeResponse(200, {"short_url": "https://rzp.io/ok"}),
    ])
    import time as time_module

    monkeypatch.setattr("arc.execute.gateway.RazorpayTestGateway._sleep",
                        lambda self, attempt, retry_after=None: slept.append(retry_after))
    gateway.create_payment_link(amount_paise=1000, reference="r", idempotency_key="k", context={})
    assert slept == ["2"]


def test_retries_are_bounded(monkeypatch, gateway):
    """An endlessly throttling provider must not hang a batch forever."""
    sent = patch_post(monkeypatch, [FakeResponse(429, text="no") for _ in range(10)])
    result = gateway.create_payment_link(
        amount_paise=1000, reference="r", idempotency_key="k", context={}
    )
    assert result.ok is False
    assert len(sent) == RazorpayTestGateway.MAX_ATTEMPTS


def test_a_business_decline_is_not_retried(monkeypatch, gateway):
    """A 400 that means "this cannot work" must fail immediately. Retrying it
    burns the rate limit budget that a genuine 429 needs."""
    sent = patch_post(monkeypatch, [FakeResponse(400, {"error": {
        "code": "BAD_REQUEST_ERROR", "description": "amount must be at least INR 1"}})])
    result = gateway.create_payment_link(
        amount_paise=1, reference="r", idempotency_key="k", context={}
    )
    assert result.ok is False
    assert result.error_code == "BAD_REQUEST_ERROR"
    assert len(sent) == 1, "a decline must not be retried"


def test_a_network_failure_is_not_recorded_as_a_payment_decline(monkeypatch, gateway):
    """A transport error means we do not know whether the customer would pay."""
    import httpx

    def boom(*args, **kwargs):
        raise httpx.ConnectError("dns failure")

    monkeypatch.setattr(httpx, "post", boom)
    monkeypatch.setattr("arc.execute.gateway.RazorpayTestGateway._sleep", lambda *a, **k: None)
    result = gateway.create_payment_link(
        amount_paise=1000, reference="r", idempotency_key="k", context={}
    )
    assert result.ok is False
    assert result.error_code == "NETWORK"


def test_an_unparseable_error_body_still_yields_a_usable_result(monkeypatch, gateway):
    patch_post(monkeypatch, [FakeResponse(403, payload=None, text="<html>Forbidden</html>")])
    result = gateway.create_payment_link(
        amount_paise=1000, reference="r", idempotency_key="k", context={}
    )
    assert result.ok is False
    assert result.error_code == "403"


# -- request shape -------------------------------------------------------------
def test_the_gateway_never_asks_razorpay_to_notify_the_customer(monkeypatch, gateway):
    """ARC owns messaging so the compliance gates and contact ledger stay
    authoritative. A gateway-side notification would send outside the quiet-hour
    and frequency caps entirely."""
    sent = patch_post(monkeypatch, [FakeResponse(200, {"short_url": "https://rzp.io/x"})])
    gateway.create_payment_link(amount_paise=1000, reference="r", idempotency_key="k", context={})
    body = sent[0]["body"]
    assert body["notify"] == {"sms": False, "email": False}
    assert body["reminder_enable"] is False


def test_the_idempotency_key_is_sent_as_a_header(monkeypatch, gateway):
    sent = patch_post(monkeypatch, [FakeResponse(200, {"short_url": "https://rzp.io/x"})])
    gateway.create_payment_link(amount_paise=1000, reference="r", idempotency_key="key_abc", context={})
    assert sent[0]["headers"]["X-Idempotency-Key"] == "key_abc"


def test_recovery_creates_a_link_rather_than_re_debiting_a_stored_token(monkeypatch, gateway):
    """Silently re-charging a saved instrument should not be a capability this
    repo has, even in test mode."""
    sent = patch_post(monkeypatch, [FakeResponse(200, {"short_url": "https://rzp.io/x"})])
    gateway.retry_payment(payment_id="pay_1", amount_paise=1000, idempotency_key="k", context={})
    assert sent[0]["url"].endswith("/payment_links")
    assert "token" not in str(sent[0]["body"]).lower()


# -- selection -----------------------------------------------------------------
def test_absent_credentials_fall_back_to_the_mock_rather_than_erroring(settings):
    """A reviewer with no credentials must still be able to run everything."""
    assert isinstance(build_gateway(settings), MockGateway)
    assert build_gateway(settings).name == "mock"


# -- outbound pacing -----------------------------------------------------------
def test_calls_are_paced_so_a_batch_does_not_throttle_itself(monkeypatch):
    """Retries were not enough. A 30-event batch fired its gateway calls in a
    burst and lost two of them to "Too many requests" even after four attempts,
    because the burst was self-inflicted."""
    slept: list[float] = []
    fake_clock = {"t": 100.0}

    monkeypatch.setattr("time.monotonic", lambda: fake_clock["t"])

    def fake_sleep(seconds):
        slept.append(seconds)
        fake_clock["t"] += seconds

    monkeypatch.setattr("time.sleep", fake_sleep)

    g = RazorpayTestGateway(key_id="rzp_test_FAKE000000000", key_secret="fake_secret")
    patch_post(monkeypatch, [FakeResponse(200, {"short_url": "https://rzp.io/x"}) for _ in range(3)])

    for i in range(3):
        g.create_payment_link(amount_paise=1000, reference=f"r{i}", idempotency_key=f"k{i}", context={})

    # First call is free; the next two each wait out the interval.
    assert len(slept) == 2, f"expected two paced waits, got {slept}"
    assert all(s > 0 for s in slept)


def test_the_first_call_is_not_delayed(monkeypatch):
    """Pacing must not add latency to a single recovery attempt."""
    slept: list[float] = []
    monkeypatch.setattr("time.sleep", lambda s: slept.append(s))
    g = RazorpayTestGateway(key_id="rzp_test_FAKE000000000", key_secret="fake_secret")
    patch_post(monkeypatch, [FakeResponse(200, {"short_url": "https://rzp.io/x"})])
    g.create_payment_link(amount_paise=1000, reference="r", idempotency_key="k", context={})
    assert slept == []


def test_a_rejection_widens_the_interval_for_every_later_call(monkeypatch, gateway):
    """This is the fix that mattered. A 429 on one call is information about the
    next call, and the first version threw it away — so every remaining action in
    the batch charged into the same wall and raising the retry count did nothing.
    """
    patch_post(monkeypatch, [
        FakeResponse(429, text="no"),
        FakeResponse(200, {"short_url": "https://rzp.io/ok"}),
    ])
    before = gateway._interval
    gateway.create_payment_link(amount_paise=1000, reference="r", idempotency_key="k", context={})
    assert gateway._interval > before
    assert gateway.throttled == 1


def test_the_interval_is_capped_so_a_batch_cannot_stall_indefinitely(monkeypatch, gateway):
    patch_post(monkeypatch, [FakeResponse(429, text="no") for _ in range(60)])
    for i in range(8):
        gateway.create_payment_link(amount_paise=1000, reference=f"r{i}",
                                    idempotency_key=f"k{i}", context={})
    assert gateway._interval <= gateway.MAX_INTERVAL_SECONDS


def test_sustained_success_narrows_the_interval_back_down(monkeypatch, gateway):
    """Otherwise one 429 early in a long batch permanently halves throughput."""
    gateway._interval = gateway.MAX_INTERVAL_SECONDS
    patch_post(monkeypatch, [FakeResponse(200, {"short_url": "https://rzp.io/x"}) for _ in range(20)])
    for i in range(15):
        gateway.create_payment_link(amount_paise=1000, reference=f"r{i}",
                                    idempotency_key=f"k{i}", context={})
    assert gateway._interval < gateway.MAX_INTERVAL_SECONDS


def test_the_interval_never_drops_below_the_measured_floor(monkeypatch, gateway):
    patch_post(monkeypatch, [FakeResponse(200, {"short_url": "https://rzp.io/x"}) for _ in range(30)])
    for i in range(25):
        gateway.create_payment_link(amount_paise=1000, reference=f"r{i}",
                                    idempotency_key=f"k{i}", context={})
    assert gateway._interval == pytest.approx(gateway.MIN_INTERVAL_SECONDS)
