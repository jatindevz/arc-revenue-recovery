"""EXECUTE — payment gateway port and its implementations.

Three implementations behind one protocol:

``MockGateway``
    Deterministic simulator. Ground-truth recovery probabilities live in
    ``SIM_RECOVERY`` below and are *the environment*, not a model output — the
    scorer has to learn them from observed outcomes. This is what makes the batch
    evaluation reproducible and what lets the holdout comparison be checked
    against a known answer. It is a simulator, and ``docs/EVALUATION.md`` says so
    plainly; the recovery figures from a mock run are a measurement of the policy
    against a stated environment, not a claim about a real merchant.

``RazorpayTestGateway``
    Real HTTP against Razorpay test mode. Refuses to construct with a live key.

There is deliberately **no live implementation.** Adding one is a decision for
whoever operates this with their own risk controls, not a default that ships in a
public repo.
"""

from __future__ import annotations

import hashlib
import logging
import random
from dataclasses import dataclass
from typing import Any, Protocol

from arc.enums import FailureClass, Method

logger = logging.getLogger("arc.gateway")


@dataclass(frozen=True)
class GatewayResult:
    ok: bool
    provider_ref: str | None = None
    error_code: str | None = None
    error_reason: str | None = None
    detail: str = ""


class PaymentGateway(Protocol):
    name: str

    def retry_payment(
        self, *, payment_id: str | None, amount_paise: int, idempotency_key: str, context: dict[str, Any]
    ) -> GatewayResult: ...

    def create_payment_link(
        self, *, amount_paise: int, reference: str, idempotency_key: str, context: dict[str, Any]
    ) -> GatewayResult: ...


# Ground-truth P(retry succeeds) by root cause, for the simulator only.
#
# Shaped from how these failures actually behave: a transient gateway error is
# very likely to clear on a second attempt, a liquidity decline depends on when
# you re-present, and an expired card will never succeed no matter how many times
# it is tried. The zeros are the important entries — they are what a naive
# "retry everything" policy burns its attempt budget on.
SIM_RECOVERY: dict[FailureClass, float] = {
    FailureClass.GATEWAY_TECHNICAL: 0.72,
    FailureClass.ISSUER_OR_PSP_DOWN: 0.24,      # low *during* the outage
    FailureClass.ISSUER_DECLINED_SOFT: 0.41,
    FailureClass.INSUFFICIENT_FUNDS: 0.28,
    FailureClass.LIMIT_EXCEEDED: 0.26,
    FailureClass.AUTH_NOT_COMPLETED: 0.05,
    FailureClass.CUSTOMER_ABANDONED: 0.04,
    FailureClass.ISSUER_DECLINED_HARD: 0.03,
    FailureClass.INSTRUMENT_INVALID: 0.0,
    FailureClass.INSTRUMENT_EXPIRED: 0.0,
    FailureClass.INSTRUMENT_BLOCKED: 0.0,
    FailureClass.RECURRING_NOT_SUPPORTED: 0.0,
    FailureClass.MANDATE_INVALID: 0.0,
    FailureClass.RISK_BLOCKED: 0.0,
    FailureClass.MERCHANT_CONFIG: 0.0,
    FailureClass.UNKNOWN: 0.08,
}

# Probability that a retry attempt itself errors out at the transport layer,
# independent of the payment outcome. Present so the executor's error handling and
# the batch circuit breaker are exercised on every run rather than only in a
# dedicated test.
SIM_TRANSPORT_ERROR_RATE = 0.03


class MockGateway:
    name = "mock"

    def __init__(self, seed: int = 20260903) -> None:
        self.seed = seed
        self.calls = 0

    def _draw(self, key: str) -> float:
        """Per-key deterministic uniform draw.

        Seeded from the idempotency key rather than a shared RNG stream, so the
        outcome of one payment does not depend on how many other payments were
        processed first. Without that, adding an event upstream would silently
        change every downstream result and the golden evaluation would be
        unreproducible.
        """
        digest = hashlib.sha256(f"{self.seed}:{key}".encode()).digest()
        return int.from_bytes(digest[:8], "big") / float(1 << 64)

    def retry_payment(
        self, *, payment_id: str | None, amount_paise: int, idempotency_key: str, context: dict[str, Any]
    ) -> GatewayResult:
        self.calls += 1
        if self._draw(f"transport:{idempotency_key}") < SIM_TRANSPORT_ERROR_RATE:
            return GatewayResult(
                False, error_code="SERVER_ERROR", error_reason="server_error",
                detail="simulated transport failure",
            )

        failure_class = context.get("failure_class")
        try:
            klass = FailureClass(failure_class) if failure_class else FailureClass.UNKNOWN
        except ValueError:
            klass = FailureClass.UNKNOWN
        probability = SIM_RECOVERY.get(klass, 0.05)

        # Timing genuinely changes the outcome for liquidity failures: the same
        # debit re-presented near salary credit clears far more often. Modelling
        # this is what makes the policy's payday scheduling worth anything in the
        # evaluation rather than a free win.
        if klass in {FailureClass.INSUFFICIENT_FUNDS, FailureClass.LIMIT_EXCEEDED}:
            if context.get("near_payday"):
                probability = min(0.95, probability * 1.9)
            if context.get("prenotified"):
                probability = min(0.95, probability * 1.35)
        if klass is FailureClass.ISSUER_OR_PSP_DOWN and context.get("downtime_cleared"):
            probability = 0.78

        # Each successive attempt on the same event is worth less. A policy that
        # ignores this looks fine on attempt one and wastes its budget on three.
        attempt = int(context.get("attempt_no", 1))
        probability *= 0.85 ** max(0, attempt - 1)

        if self._draw(f"outcome:{idempotency_key}") < probability:
            return GatewayResult(True, provider_ref=f"pay_sim_{idempotency_key[-12:]}")
        return GatewayResult(
            False,
            error_code=str(context.get("error_code") or "GATEWAY_ERROR"),
            error_reason=str(context.get("error_reason") or "payment_failed"),
            detail="simulated decline",
        )

    def create_payment_link(
        self, *, amount_paise: int, reference: str, idempotency_key: str, context: dict[str, Any]
    ) -> GatewayResult:
        self.calls += 1
        digest = hashlib.sha256(idempotency_key.encode()).hexdigest()[:14]
        return GatewayResult(True, provider_ref=f"https://rzp.io/i/sim_{digest}")


class RazorpayTestGateway:
    """Real Razorpay HTTP, test mode only.

    Two guards, both intentional:

    * The constructor calls the shared live-key check, so this class cannot be
      instantiated with an ``rzp_live_`` credential even if a caller bypasses
      application startup.
    * ``retry_payment`` does not re-debit a saved token. It creates a fresh
      **payment link** for the customer to complete. Silently re-charging a stored
      instrument through a public demo is exactly the capability that should not
      exist in this repo; recovery via an authenticated link is both compliant
      under the AFA rules and safe to hand a reviewer.
    """

    name = "razorpay_test"
    API_BASE = "https://api.razorpay.com/v1"

    # Razorpay throttles; a burst of recovery attempts in one batch will hit it.
    # Backoff is bounded and jittered rather than fixed: a fixed sleep makes every
    # parked call wake at the same instant and re-collide.
    RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
    MAX_ATTEMPTS = 5

    # These numbers were measured, not guessed. Six sequential payment-link
    # creations at 1.5s spacing against test mode returned 200 five times — the
    # fifth taking 5.8s, the usual sign of an approaching limit — then 429 with
    # `retry-after: 3`. Razorpay sends no X-RateLimit-* headers, so there is no
    # budget to read proactively and no published per-endpoint figure to code to.
    #
    # So the interval adapts rather than being tuned. A 429 on call N is
    # information about calls N+1 onward, and the first version of this discarded
    # it: every later call in the batch charged into the same wall, which is why
    # raising the retry count alone never fixed anything. On a rejection the
    # interval doubles; on success it decays back toward the floor. The client
    # discovers the limit instead of asserting one, and keeps working if Razorpay
    # changes it.
    MIN_INTERVAL_SECONDS = 1.0
    MAX_INTERVAL_SECONDS = 8.0

    def __init__(self, key_id: str, key_secret: str, *, timeout: float = 20.0) -> None:
        from arc.config import check_razorpay_key

        check_razorpay_key(key_id, enforce=True)
        self.key_id = key_id
        self.key_secret = key_secret
        self.timeout = timeout
        self.calls = 0
        self.throttled = 0
        self._interval = self.MIN_INTERVAL_SECONDS
        # None rather than 0.0. A zero sentinel is indistinguishable from a clock
        # that legitimately reads zero, which is not hypothetical — it is what a
        # frozen or offset monotonic clock does, and it would silently disable
        # pacing entirely.
        self._last_call_at: float | None = None

    def _pace(self) -> None:
        import time

        if self._last_call_at is not None:
            elapsed = time.monotonic() - self._last_call_at
            if elapsed < self._interval:
                time.sleep(self._interval - elapsed)
        self._last_call_at = time.monotonic()

    def _widen(self) -> None:
        self.throttled += 1
        self._interval = min(self._interval * 2, self.MAX_INTERVAL_SECONDS)

    def _narrow(self) -> None:
        self._interval = max(self._interval * 0.9, self.MIN_INTERVAL_SECONDS)

    def _post(self, path: str, body: dict[str, Any], idempotency_key: str) -> GatewayResult:
        import httpx

        last: GatewayResult | None = None
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            self.calls += 1
            self._pace()
            try:
                response = httpx.post(
                    f"{self.API_BASE}{path}",
                    json=body,
                    auth=(self.key_id, self.key_secret),
                    timeout=self.timeout,
                    headers={"X-Idempotency-Key": idempotency_key},
                )
            except Exception as exc:
                # Network failure is not a payment decline. Reported as an error so
                # the executor does not record a false "customer did not pay".
                last = GatewayResult(False, error_code="NETWORK", detail=str(exc)[:200])
                if attempt < self.MAX_ATTEMPTS:
                    self._sleep(attempt)
                    continue
                return last

            if response.status_code in self.RETRY_STATUSES:
                self._widen()
                if attempt < self.MAX_ATTEMPTS:
                    logger.warning(
                        "razorpay %s on %s, attempt %d/%d; interval now %.1fs",
                        response.status_code, path, attempt, self.MAX_ATTEMPTS, self._interval,
                    )
                    self._sleep(attempt, retry_after=response.headers.get("Retry-After"))
                    continue
                logger.warning(
                    "razorpay %s on %s after %d attempts; giving up on this action",
                    response.status_code, path, self.MAX_ATTEMPTS,
                )
                return self._interpret(response)

            self._narrow()
            return self._interpret(response)

        return last or GatewayResult(False, error_code="UNKNOWN", detail="no response")

    def _sleep(self, attempt: int, *, retry_after: str | None = None) -> None:
        import time

        if retry_after:
            try:
                time.sleep(min(float(retry_after), 30.0))
                return
            except ValueError:
                pass
        time.sleep(min(2.0 ** (attempt - 1), 8.0) * (0.5 + random.random()))

    def _interpret(self, response: Any) -> GatewayResult:
        if response.status_code >= 400:
            try:
                error = (response.json() or {}).get("error") or {}
            except Exception:
                error = {}
            description = str(error.get("description") or response.text)
            # A reference_id collision means a link for this exact recovery attempt
            # already exists. That is the idempotency guarantee working, not a
            # failed recovery, and recording it as a failure would tell an operator
            # the customer was never contacted when in fact they were. Razorpay
            # enforces uniqueness on reference_id independently of the
            # X-Idempotency-Key header, so this is reachable in normal operation.
            if "already exists" in description.lower():
                return GatewayResult(
                    True,
                    provider_ref="razorpay:duplicate_reference",
                    detail="a payment link for this attempt already exists; treated as already sent",
                )
            return GatewayResult(
                False,
                error_code=str(error.get("code") or response.status_code),
                error_reason=str(error.get("reason") or "unknown"),
                detail=description[:300],
            )
        data = response.json() or {}
        return GatewayResult(True, provider_ref=str(data.get("short_url") or data.get("id") or ""))

    def create_payment_link(
        self, *, amount_paise: int, reference: str, idempotency_key: str, context: dict[str, Any]
    ) -> GatewayResult:
        body = {
            "amount": amount_paise,
            "currency": "INR",
            "accept_partial": False,
            "reference_id": reference[:39],
            "description": "Complete your pending payment",
            "notify": {"sms": False, "email": False},
            # ARC owns customer messaging so the compliance gates and the contact
            # ledger stay authoritative. Letting the gateway notify independently
            # would put sends outside the quiet-hour and frequency caps.
            "reminder_enable": False,
        }
        return self._post("/payment_links", body, idempotency_key)

    def retry_payment(
        self, *, payment_id: str | None, amount_paise: int, idempotency_key: str, context: dict[str, Any]
    ) -> GatewayResult:
        # Keyed on the idempotency key, not the payment id. Razorpay enforces
        # uniqueness on reference_id, and a payment id is stable across attempts —
        # so `arc_{payment_id}` collided on the second attempt against the same
        # failure and Razorpay refused the request. The idempotency key already
        # encodes (event, action, attempt_no), which is exactly the granularity at
        # which a distinct link should exist.
        return self.create_payment_link(
            amount_paise=amount_paise,
            reference=idempotency_key,
            idempotency_key=idempotency_key,
            context=context,
        )


def build_gateway(settings: Any) -> PaymentGateway:
    """Select an implementation from configuration.

    Falls back to the mock rather than erroring when credentials are absent, so a
    reviewer can clone and run with no setup at all.
    """
    if settings.razorpay.configured:
        logger.info("using Razorpay TEST gateway (key %s...)", settings.razorpay.key_id[:12])
        return RazorpayTestGateway(settings.razorpay.key_id, settings.razorpay.key_secret)
    logger.info("no Razorpay credentials; using deterministic mock gateway")
    return MockGateway(seed=settings.seed)
