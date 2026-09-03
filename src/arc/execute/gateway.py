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

    def __init__(self, key_id: str, key_secret: str, *, timeout: float = 20.0) -> None:
        from arc.config import check_razorpay_key

        check_razorpay_key(key_id, enforce=True)
        self.key_id = key_id
        self.key_secret = key_secret
        self.timeout = timeout
        self.calls = 0

    def _post(self, path: str, body: dict[str, Any], idempotency_key: str) -> GatewayResult:
        import httpx

        self.calls += 1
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
            return GatewayResult(False, error_code="NETWORK", detail=str(exc)[:200])

        if response.status_code >= 400:
            try:
                error = (response.json() or {}).get("error") or {}
            except Exception:
                error = {}
            return GatewayResult(
                False,
                error_code=str(error.get("code") or response.status_code),
                error_reason=str(error.get("reason") or "unknown"),
                detail=str(error.get("description") or response.text)[:300],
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
        return self.create_payment_link(
            amount_paise=amount_paise,
            reference=f"arc_{payment_id or idempotency_key}",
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
