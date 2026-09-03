"""Synthetic data generation and outcome simulation.

Why synthetic. Real payment-failure data is merchant-confidential and contains
customer PII; there is no public dataset of Indian payment failures with recovery
outcomes. So the environment is generated, and ``docs/EVALUATION.md`` states that
plainly. What matters is that the generator is not tuned to make ARC look good:

* The **ground-truth recovery probabilities live in the gateway simulator**
  (``execute/gateway.py``), not here, and the scorer never sees them. It has to
  learn them from observed outcomes like any model would.
* Roughly a third of generated failures are **unrecoverable by construction**
  (expired cards, revoked mandates, hard declines). A policy that retries
  everything is supposed to lose money on this dataset.
* The error-reason mix includes strings deliberately **absent from
  ``taxonomy.yaml``**, so the LLM fallback and the human-review queue are
  exercised on every run rather than only in a unit test.
* Historical training data is generated with **randomised action assignment**.
  That is not decoration: uplift is only identifiable when the action is
  independent of the covariates. Training an uplift model on data where a previous
  policy chose the actions would confound the estimate with that policy's own
  targeting, which is the standard trap in this problem.

Method mix reflects Indian reality — UPI-dominant, cards second — because the
recoverability of the portfolio depends heavily on it: a UPI collect request that
expired is a very different prospect from a declined card.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

# (method, weight) — UPI-dominant, matching Indian transaction reality.
METHOD_WEIGHTS = [("upi", 0.56), ("card", 0.27), ("netbanking", 0.11), ("wallet", 0.06)]

# (error_reason, error_code, error_source, error_step, weight, description)
# Weights within each method are shaped so the portfolio contains a realistic
# proportion of genuinely unrecoverable failures.
FAILURE_PROFILES: dict[str, list[tuple[str, str, str, str, float, str]]] = {
    "upi": [
        ("upi_collect_request_expired", "BAD_REQUEST_ERROR", "customer", "payment_authentication", 0.30, "Collect request expired"),
        ("insufficient_funds", "BAD_REQUEST_ERROR", "customer", "payment_authorization", 0.20, "Insufficient balance in account"),
        ("payment_cancelled_by_customer", "BAD_REQUEST_ERROR", "customer", "payment_authentication", 0.14, "Payment cancelled by user"),
        ("issuer_down", "GATEWAY_ERROR", "issuer", "payment_authorization", 0.12, "Remitter bank is not responding"),
        ("invalid_vpa", "BAD_REQUEST_ERROR", "customer", "payment_initiation", 0.08, "VPA does not exist"),
        ("payment_timeout", "GATEWAY_ERROR", "gateway", "payment_authorization", 0.07, "Transaction timed out at PSP"),
        ("payment_limit_exceeded", "BAD_REQUEST_ERROR", "customer", "payment_authorization", 0.05, "Per transaction limit exceeded"),
        # Not in taxonomy.yaml on purpose: exercises the LLM fallback path.
        ("upi_psp_node_unreachable", "GATEWAY_ERROR", "gateway", "payment_authorization", 0.04, "PSP node unreachable, NPCI RC U30"),
    ],
    "card": [
        ("insufficient_funds", "BAD_REQUEST_ERROR", "customer", "payment_authorization", 0.19, "Insufficient funds"),
        ("payment_declined_by_bank", "GATEWAY_ERROR", "bank", "payment_authorization", 0.17, "Do not honour"),
        ("authentication_failed", "BAD_REQUEST_ERROR", "customer", "payment_authentication", 0.15, "3DS authentication failed"),
        ("card_expired", "BAD_REQUEST_ERROR", "customer", "payment_initiation", 0.11, "Card has expired"),
        ("incorrect_card_details", "BAD_REQUEST_ERROR", "customer", "payment_initiation", 0.09, "Card number is invalid"),
        ("gateway_technical_error", "GATEWAY_ERROR", "gateway", "payment_authorization", 0.08, "Gateway technical error, retry"),
        ("card_blocked", "BAD_REQUEST_ERROR", "customer", "payment_authorization", 0.06, "Card blocked by issuer"),
        ("card_not_supported_for_recurring", "BAD_REQUEST_ERROR", "customer", "payment_initiation", 0.05, "Card not enabled for recurring"),
        ("international_transaction_not_allowed", "BAD_REQUEST_ERROR", "customer", "payment_authorization", 0.04, "International not enabled"),
        # Also absent from taxonomy.yaml: raw acquirer response-code text.
        ("acquirer_rc_91_issuer_switch_inoperative", "GATEWAY_ERROR", "issuer", "payment_authorization", 0.06, "RC 91 issuer switch inoperative, retry post 1400hrs"),
    ],
    "netbanking": [
        ("payment_declined_by_bank", "GATEWAY_ERROR", "bank", "payment_authorization", 0.26, "Transaction declined by bank"),
        ("bank_down", "GATEWAY_ERROR", "issuer", "payment_authorization", 0.24, "Bank server unavailable"),
        ("authentication_failed", "BAD_REQUEST_ERROR", "customer", "payment_authentication", 0.20, "Netbanking login failed"),
        ("payment_cancelled_by_customer", "BAD_REQUEST_ERROR", "customer", "payment_authentication", 0.18, "User aborted at bank page"),
        ("server_error", "SERVER_ERROR", "internal", "payment_authorization", 0.12, "Internal server error"),
    ],
    "wallet": [
        ("insufficient_funds", "BAD_REQUEST_ERROR", "customer", "payment_authorization", 0.44, "Insufficient wallet balance"),
        ("payment_cancelled_by_customer", "BAD_REQUEST_ERROR", "customer", "payment_authentication", 0.26, "User cancelled"),
        ("gateway_technical_error", "GATEWAY_ERROR", "gateway", "payment_authorization", 0.18, "Wallet gateway error"),
        ("account_blocked", "BAD_REQUEST_ERROR", "customer", "payment_authorization", 0.12, "Wallet account frozen"),
    ],
}

# Mandate-debit returns do not come from Razorpay's payment error enum. They
# originate at the sponsor bank and travel back through NPCI on the NACH /
# e-mandate / UPI AutoPay return feed, which a merchant receives as a separate
# file or callback and normalises into the same failure shape. Their codes sit
# outside the payments taxonomy by construction, and the reason text is whatever
# the destination bank's core system wrote — free-form, bank-specific, and not
# something you can pre-write a regex for without having seen it first. These are
# the events that reach the LLM classifier, and each one it resolves is filed as a
# taxonomy proposal a human can promote into a deterministic rule.
MANDATE_RETURN_PROFILES: list[tuple[str, str, str, str, float, str]] = [
    ("nach_return_arn_09", "MANDATE_RETURN", "sponsor_bank", "mandate_debit", 0.30,
     "ARN 09 refer to remitter branch, funds position unclear at debit time"),
    ("nach_return_umrn_unregistered", "MANDATE_RETURN", "npci", "mandate_debit", 0.19,
     "UMRN not present in destination CBS mandate master"),
    ("nach_return_arn_02", "MANDATE_RETURN", "sponsor_bank", "mandate_debit", 0.17,
     "ARN 02 payer authorisation withdrawn at sponsor branch"),
    ("upi_autopay_rc_u69", "MANDATE_RETURN", "npci", "mandate_debit", 0.14,
     "RC U69 execution outside permitted debit window for this UMRN"),
    ("nach_return_arn_23", "MANDATE_RETURN", "sponsor_bank", "mandate_debit", 0.12,
     "ARN 23 destination account marked dormant per CBS flag"),
    ("emandate_dest_bank_offline", "MANDATE_RETURN", "sponsor_bank", "mandate_debit", 0.08,
     "Destination CBS did not respond before settlement cut-off, no debit posted"),
]

# Share of recurring failures that arrive on the mandate-return feed rather than
# as a payment.failed webhook.
MANDATE_RETURN_FRACTION = 0.22

CARD_NETWORKS = ["Visa", "MasterCard", "RuPay", "American Express"]
CARD_ISSUERS = ["HDFC", "ICICI", "SBIN", "AXIS", "KOTAK", "IDFC"]
BANKS = ["HDFC", "ICICI", "SBIN", "AXIS", "KKBK", "PUNB", "UTIB"]
VPA_HANDLES = ["okhdfcbank", "okaxis", "oksbi", "ybl", "paytm", "apl"]
MERCHANT_CATEGORIES = ["ecommerce", "mutual_fund_subscription", "insurance_premium", "saas", "edtech"]


def _weighted(rng: random.Random, options: list[tuple[Any, float]]) -> Any:
    total = sum(weight for _, weight in options)
    draw = rng.random() * total
    cumulative = 0.0
    for value, weight in options:
        cumulative += weight
        if draw <= cumulative:
            return value
    return options[-1][0]


@dataclass
class GeneratorConfig:
    n_customers: int = 260
    seed: int = 20260903
    recurring_fraction: float = 0.42
    dnc_fraction: float = 0.04
    whatsapp_optin_fraction: float = 0.38
    promo_consent_fraction: float = 0.22
    # A live issuer outage during the batch window, so the downtime gate and the
    # park-and-retry path are exercised rather than merely present.
    downtime_bank: str = "SBIN"
    downtime_hours: float = 4.0


def make_customers(config: GeneratorConfig) -> list[dict[str, Any]]:
    rng = random.Random(config.seed)
    customers: list[dict[str, Any]] = []
    for i in range(config.n_customers):
        customer_id = f"cust_{i:05d}"
        tenure = int(abs(rng.gauss(240, 200)))
        prior_failures = rng.choices([0, 1, 2, 3, 5, 8], weights=[42, 26, 15, 9, 5, 3])[0]
        prior_recoveries = rng.randint(0, max(0, prior_failures))
        customers.append(
            {
                "customer_id": customer_id,
                "contact_hash": hashlib.sha256(f"+9198{i:08d}".encode()).hexdigest()[:32],
                "email_hash": hashlib.sha256(f"user{i}@example.invalid".encode()).hexdigest()[:32],
                "has_sms_consent": rng.random() > 0.03,
                "has_whatsapp_consent": rng.random() < config.whatsapp_optin_fraction,
                "has_promo_consent": rng.random() < config.promo_consent_fraction,
                "do_not_contact": rng.random() < config.dnc_fraction,
                "prior_failures_90d": prior_failures,
                "prior_recoveries_90d": prior_recoveries,
                "tenure_days": tenure,
                # Long-tailed: a few high-value customers carry most of the value,
                # which is what makes value-weighted metrics differ from count ones.
                "lifetime_value_paise": int(abs(rng.lognormvariate(11.2, 1.15)) * 100),
            }
        )
    return customers


def make_webhook(
    rng: random.Random,
    customer: dict[str, Any],
    *,
    occurred_at: datetime,
    merchant_id: str,
    recurring: bool,
    index: int,
) -> dict[str, Any]:
    """One Razorpay-shaped ``payment.failed`` webhook envelope.

    Emitted in the real webhook shape rather than as a convenient flat dict, so the
    normalizer under test is the same code that will face live traffic.
    """
    method = _weighted(rng, [(m, w) for m, w in METHOD_WEIGHTS])
    if recurring and method in {"upi", "wallet"}:
        # Recurring debits in India run over cards, e-mandate/netbanking and UPI
        # AutoPay; a one-off wallet top-up is not a mandate.
        method = rng.choice(["card", "netbanking", "upi"])

    profile = _weighted(rng, [(p, p[4]) for p in FAILURE_PROFILES[method]])
    reason, code, source, step, _, description = profile

    # A slice of recurring failures arrives on the mandate-return feed instead,
    # carrying sponsor-bank text the payments taxonomy has never been shown.
    if recurring and rng.random() < MANDATE_RETURN_FRACTION:
        mandate_profile = _weighted(rng, [(p, p[4]) for p in MANDATE_RETURN_PROFILES])
        reason, code, source, step, _, description = mandate_profile

    # Amount distribution differs by mandate type: SIPs and premiums cluster at
    # round figures and run larger, which is what pushes some of them over the AFA
    # threshold and forces the re-authentication path.
    category = rng.choice(MERCHANT_CATEGORIES) if recurring else "ecommerce"
    if category in {"mutual_fund_subscription", "insurance_premium"}:
        amount = rng.choice([50_000, 100_000, 250_000, 500_000, 1_000_000, 2_500_000])
    elif recurring:
        amount = rng.choice([29_900, 49_900, 99_900, 149_900, 299_900])
    else:
        amount = int(abs(rng.lognormvariate(7.4, 1.05)) * 100)
    amount = max(1_000, amount)

    seed_material = f"{index}:{customer['customer_id']}"
    payment_id = f"pay_{hashlib.sha256(seed_material.encode()).hexdigest()[:14]}"
    entity: dict[str, Any] = {
        "id": payment_id,
        "entity": "payment",
        "amount": amount,
        "currency": "INR",
        "status": "failed",
        "order_id": f"order_{index:07d}",
        "method": method,
        "customer_id": customer["customer_id"],
        "international": rng.random() < 0.03,
        "captured": False,
        "created_at": int(occurred_at.timestamp()),
        "error": {
            "code": code,
            "description": description,
            "source": source,
            "step": step,
            "reason": reason,
        },
    }
    if method == "card":
        entity["card"] = {
            "last4": f"{rng.randint(0, 9999):04d}",
            "network": rng.choice(CARD_NETWORKS),
            "type": rng.choice(["debit", "credit"]),
            "issuer": rng.choice(CARD_ISSUERS),
            "international": entity["international"],
        }
    if method == "netbanking":
        entity["bank"] = rng.choice(BANKS)
    if method == "upi":
        entity["vpa"] = f"user{index}@{rng.choice(VPA_HANDLES)}"
    if recurring:
        entity["subscription_id"] = f"sub_{index:07d}"
        entity["token_id"] = f"token_{index:07d}"
        entity["invoice_id"] = f"inv_{index:07d}"
        entity["recurring"] = True

    return {
        "entity": "event",
        "account_id": merchant_id,
        "event": "payment.failed",
        "contains": ["payment"],
        "payload": {"payment": {"entity": entity}},
        "created_at": int(occurred_at.timestamp()),
        # Not part of Razorpay's schema. Carried through so the simulator can apply
        # the correct AFA ceiling and amount profile; a real deployment reads the
        # category from its own merchant record.
        "arc_merchant_category": category,
    }


def generate_batch(
    config: GeneratorConfig,
    *,
    n_events: int,
    merchant_id: str = "acc_ARCDEMO001",
    window_hours: int = 48,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(webhooks, customers)`` for a live recovery batch."""
    rng = random.Random(config.seed + 7)
    customers = make_customers(config)
    anchor = now or datetime.now(timezone.utc)

    webhooks: list[dict[str, Any]] = []
    for i in range(n_events):
        customer = customers[rng.randrange(len(customers))]
        # Failures cluster in the evening peak rather than spreading uniformly,
        # which is what makes the quiet-hours gate actually bite on a real batch.
        hours_back = rng.random() * window_hours
        occurred = anchor - timedelta(hours=hours_back)
        if rng.random() < 0.45:
            occurred = occurred.replace(hour=rng.choice([20, 21, 22, 23, 0, 1]))
        webhooks.append(
            make_webhook(
                rng,
                customer,
                occurred_at=occurred,
                merchant_id=merchant_id,
                recurring=rng.random() < config.recurring_fraction,
                index=i,
            )
        )
    return webhooks, customers
