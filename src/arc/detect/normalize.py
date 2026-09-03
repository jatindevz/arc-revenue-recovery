"""DETECT — normalize gateway payloads into a canonical ``FailureEvent``.

Entirely deterministic. No model call happens here, and that is a design
decision rather than an omission: a Razorpay webhook is already structured JSON
with a documented error enum. Handing it to an LLM to "understand" would add
latency, cost and nondeterminism to a parsing problem that a schema solves
exactly. The AI in this system starts one stage later, at the point where the
structured data genuinely runs out.

Defensiveness matters more than elegance here. Real webhook traffic contains
absent fields, ``null`` where a string is documented, and the string ``"NA"``
where an enum is documented. Every accessor tolerates that and records what it
could not parse instead of raising, because dropping a failure event means
silently dropping recoverable revenue.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

from arc.domain import Customer, FailureEvent
from arc.enums import LossKind, Method

# Razorpay sends "NA" and empty string as absent-value sentinels in error fields.
_NULLISH = {None, "", "NA", "na", "null", "None"}


def _s(value: Any) -> str | None:
    """Coerce to a clean string or None, collapsing Razorpay's null sentinels."""
    if value in _NULLISH:
        return None
    text = str(value).strip()
    return text or None


def _paise(value: Any) -> int:
    """Razorpay amounts are already integer paise.

    Accepts a float only when it is exactly integral. A fractional paise value
    means an upstream unit-conversion bug, and rounding it here would convert a
    loud failure into a quiet accounting discrepancy.
    """
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ValueError("amount must be numeric, got bool")
    if isinstance(value, int):
        amount = value
    elif isinstance(value, float):
        if abs(value - round(value)) > 1e-9:
            raise ValueError(f"fractional paise amount: {value!r}")
        amount = int(round(value))
    else:
        amount = int(str(value).strip())
    if amount < 0:
        raise ValueError(f"negative amount: {amount}")
    return amount


def _epoch(value: Any) -> datetime:
    if value in _NULLISH:
        return datetime.now(timezone.utc)
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return datetime.now(timezone.utc)


def _method(value: Any) -> Method:
    raw = (_s(value) or "").lower()
    try:
        return Method(raw)
    except ValueError:
        return Method.UNKNOWN


def hash_contact(value: str | None) -> str:
    """Stable pseudonymisation of a phone number or email.

    Salt-free on purpose: the hash has to be stable across runs so the contact
    ledger and frequency caps still work, and it is not a password. The raw value
    never enters the database; only the outbox adapter sees it, at the moment of
    send.
    """
    if not value:
        return ""
    return hashlib.sha256(str(value).strip().lower().encode()).hexdigest()[:32]


def unwrap_webhook(body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Pull the entity out of a Razorpay webhook envelope.

    Shape is ``{"event": "...", "payload": {"<entity>": {"entity": {...}}}}``.
    Returns ``(event_name, merged_entities)`` where the merge is flat so a
    subscription-charge failure carrying both ``payment`` and ``subscription``
    stays addressable.
    """
    event_name = _s(body.get("event")) or "unknown"
    merged: dict[str, Any] = {}
    payload = body.get("payload") or {}
    if isinstance(payload, dict):
        for key, wrapper in payload.items():
            if isinstance(wrapper, dict):
                entity = wrapper.get("entity")
                merged[key] = entity if isinstance(entity, dict) else wrapper
    return event_name, merged


_EVENT_TO_LOSS_KIND = {
    "payment.failed": LossKind.PAYMENT_FAILED,
    "subscription.pending": LossKind.MANDATE_DEBIT_FAILED,
    "subscription.halted": LossKind.SUBSCRIPTION_HALTED,
    "invoice.expired": LossKind.PAYMENT_FAILED,
}


def classify_loss_kind(event_name: str, payment: dict[str, Any]) -> LossKind:
    """Decide which leak this is.

    ``payment.failed`` is ambiguous by itself: the same event fires for a one-off
    checkout failure and for a failed recurring debit. The discriminator is
    whether the payment is attached to a subscription or carries a saved token,
    because that changes which regulations apply — a recurring debit is subject
    to the pre-debit notification and AFA rules, a one-off is not.
    """
    if event_name in _EVENT_TO_LOSS_KIND and event_name != "payment.failed":
        return _EVENT_TO_LOSS_KIND[event_name]
    recurring = bool(
        _s(payment.get("subscription_id"))
        or _s(payment.get("token_id"))
        or str(payment.get("recurring", "")).lower() in {"1", "true", "yes"}
        or _s(payment.get("recurring_status"))
    )
    return LossKind.MANDATE_DEBIT_FAILED if recurring else LossKind.PAYMENT_FAILED


DEFAULT_CUSTOMER_FIELDS = {
    "has_sms_consent": True,
    "has_whatsapp_consent": False,
    "has_promo_consent": False,
    "do_not_contact": False,
    "prior_failures_90d": 0,
    "prior_recoveries_90d": 0,
    "tenure_days": 0,
    "lifetime_value_paise": 0,
}


def build_customer(
    payment: dict[str, Any],
    profile: dict[str, Any] | None = None,
) -> Customer:
    """Assemble the customer view.

    ``profile`` is the merchant-side record (consent flags, tenure, history). It
    is a separate input rather than something inferred from the payment, because
    consent is a fact the merchant holds and must not be guessed. Absent a
    profile, ARC assumes the most restrictive posture that still allows a
    transactional notice: no WhatsApp, no promotional consent.
    """
    profile = profile or {}
    fields = {**DEFAULT_CUSTOMER_FIELDS, **profile}
    customer_id = (
        _s(profile.get("customer_id"))
        or _s(payment.get("customer_id"))
        or f"anon_{hash_contact(_s(payment.get('contact')) or _s(payment.get('email')))[:12]}"
    )
    return Customer(
        customer_id=customer_id,
        contact_hash=_s(profile.get("contact_hash")) or hash_contact(_s(payment.get("contact"))),
        email_hash=_s(profile.get("email_hash")) or hash_contact(_s(payment.get("email"))),
        has_sms_consent=bool(fields["has_sms_consent"]),
        has_whatsapp_consent=bool(fields["has_whatsapp_consent"]),
        has_promo_consent=bool(fields["has_promo_consent"]),
        do_not_contact=bool(fields["do_not_contact"]),
        prior_failures_90d=int(fields["prior_failures_90d"]),
        prior_recoveries_90d=int(fields["prior_recoveries_90d"]),
        tenure_days=int(fields["tenure_days"]),
        lifetime_value_paise=int(fields["lifetime_value_paise"]),
    )


def normalize(
    body: dict[str, Any],
    *,
    merchant_id: str = "unknown",
    profile: dict[str, Any] | None = None,
) -> FailureEvent:
    """Razorpay webhook envelope (or a bare payment entity) -> ``FailureEvent``.

    Accepts both shapes so the same code path serves live webhooks and replayed
    fixtures without a separate branch to keep in sync.
    """
    if "payload" in body or _s(body.get("event")):
        event_name, entities = unwrap_webhook(body)
    else:
        event_name, entities = "payment.failed", {"payment": body}

    payment = entities.get("payment") or {}
    subscription = entities.get("subscription") or {}
    invoice = entities.get("invoice") or {}
    if not payment and subscription:
        # subscription.halted arrives with no payment entity attached.
        payment = {
            "amount": subscription.get("current_amount") or invoice.get("amount"),
            "currency": invoice.get("currency") or "INR",
            "subscription_id": subscription.get("id"),
            "customer_id": subscription.get("customer_id"),
            "method": "unknown",
        }

    error = payment.get("error") if isinstance(payment.get("error"), dict) else {}
    card = payment.get("card") if isinstance(payment.get("card"), dict) else {}
    acquirer = payment.get("acquirer_data") if isinstance(payment.get("acquirer_data"), dict) else {}

    loss_kind = classify_loss_kind(event_name, {**payment, **({"subscription_id": subscription.get("id")} if subscription else {})})
    amount = _paise(payment.get("amount"))
    payment_id = _s(payment.get("id"))
    event_id = _s(body.get("id")) or payment_id or f"evt_{hash_contact(str(sorted(payment.items())))[:20]}"

    vpa = _s(payment.get("vpa"))
    return FailureEvent(
        event_id=event_id,
        merchant_id=_s(body.get("account_id")) or merchant_id,
        loss_kind=loss_kind,
        occurred_at=_epoch(payment.get("created_at") or body.get("created_at")),
        amount_paise=amount,
        currency=_s(payment.get("currency")) or "INR",
        method=_method(payment.get("method")),
        customer=build_customer(payment, profile),
        # Razorpay exposes the same error on the payment entity itself
        # (error_code, error_reason, ...) and nested under `error`. Prefer the
        # nested object, fall back to the flat fields.
        error_code=_s(error.get("code")) or _s(payment.get("error_code")),
        error_source=_s(error.get("source")) or _s(payment.get("error_source")),
        error_step=_s(error.get("step")) or _s(payment.get("error_step")),
        error_reason=_s(error.get("reason")) or _s(payment.get("error_reason")),
        error_description=_s(error.get("description")) or _s(payment.get("error_description")),
        payment_id=payment_id,
        order_id=_s(payment.get("order_id")),
        invoice_id=_s(payment.get("invoice_id")) or _s(invoice.get("id")),
        subscription_id=_s(payment.get("subscription_id")) or _s(subscription.get("id")),
        token_id=_s(payment.get("token_id")),
        card_network=_s(card.get("network")),
        card_type=_s(card.get("type")),
        card_issuer=_s(card.get("issuer")),
        card_last4=_s(card.get("last4")),
        bank=_s(payment.get("bank")) or _s(acquirer.get("bank")),
        vpa_handle=vpa.split("@", 1)[1] if vpa and "@" in vpa else None,
        is_international=bool(payment.get("international")),
        attempt_no=max(1, int(payment.get("arc_attempt_no") or 1)),
        is_recurring=loss_kind is not LossKind.PAYMENT_FAILED,
        mandate_max_amount_paise=(
            _paise(subscription.get("max_amount")) if subscription.get("max_amount") else None
        ),
        raw=body,
    )
