"""Canonical domain model for ARC.

Two rules that hold everywhere in this package:

1. Money is an ``int`` count of paise. Never a float, never rupees. Every
   boundary that ingests money converts once, at the edge, and asserts.
2. Time is a timezone-aware UTC ``datetime``. Compliance windows (TRAI quiet
   hours, RBI pre-debit notice) are evaluated in Asia/Kolkata by converting at
   the point of the check, never by storing local time.

The dataclasses here are deliberately plain stdlib. The core pipeline must be
importable and testable without FastAPI, pandas or scikit-learn present.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


class Method(str, enum.Enum):
    """Razorpay payment method. Mirrors the documented ``payment.method`` enum."""

    CARD = "card"
    NETBANKING = "netbanking"
    UPI = "upi"
    WALLET = "wallet"
    EMI = "emi"
    CARDLESS_EMI = "cardless_emi"
    PAYLATER = "paylater"
    UNKNOWN = "unknown"


class LossKind(str, enum.Enum):
    """Which revenue-leak this event represents.

    Scoped deliberately narrow. ARC handles failed one-off payments and failed
    recurring debits; it does not attempt checkout abandonment or B2B
    receivables. Breadth without depth is the failure mode of this track.
    """

    PAYMENT_FAILED = "payment_failed"
    MANDATE_DEBIT_FAILED = "mandate_debit_failed"
    SUBSCRIPTION_HALTED = "subscription_halted"


class FailureClass(str, enum.Enum):
    """Root-cause classes. Closed enum, on purpose.

    The LLM fallback in ``diagnose`` may only emit a member of this enum. A
    proposal outside it is discarded and the event is escalated to a human,
    rather than silently widening the taxonomy at runtime.
    """

    INSUFFICIENT_FUNDS = "insufficient_funds"
    ISSUER_DECLINED_SOFT = "issuer_declined_soft"
    ISSUER_DECLINED_HARD = "issuer_declined_hard"
    ISSUER_OR_PSP_DOWN = "issuer_or_psp_down"
    GATEWAY_TECHNICAL = "gateway_technical"
    AUTH_NOT_COMPLETED = "auth_not_completed"
    CUSTOMER_ABANDONED = "customer_abandoned"
    INSTRUMENT_INVALID = "instrument_invalid"
    INSTRUMENT_EXPIRED = "instrument_expired"
    INSTRUMENT_BLOCKED = "instrument_blocked"
    LIMIT_EXCEEDED = "limit_exceeded"
    MANDATE_INVALID = "mandate_invalid"
    RECURRING_NOT_SUPPORTED = "recurring_not_supported"
    RISK_BLOCKED = "risk_blocked"
    MERCHANT_CONFIG = "merchant_config"
    UNKNOWN = "unknown"


class Retryability(str, enum.Enum):
    """What class of intervention the root cause even permits.

    This gate runs before any expected-value arithmetic. A ``TERMINAL`` cause
    cannot be rescued by spending money on it, so it never reaches the policy
    engine's scoring path.
    """

    AUTO_RETRYABLE = "auto_retryable"
    RETRY_AFTER_WINDOW = "retry_after_window"
    CUSTOMER_ACTION_REQUIRED = "customer_action_required"
    TERMINAL = "terminal"
    UNKNOWN = "unknown"


class ActionType(str, enum.Enum):
    NO_ACTION = "no_action"
    AUTO_RETRY = "auto_retry"
    RETRY_AFTER_DOWNTIME = "retry_after_downtime"
    PRENOTIFY_THEN_DEBIT = "prenotify_then_debit"
    NUDGE_WITH_PAYMENT_LINK = "nudge_with_payment_link"
    NUDGE_UPDATE_INSTRUMENT = "nudge_update_instrument"
    OFFER_ALT_METHOD = "offer_alt_method"
    HUMAN_REVIEW = "human_review"


class Channel(str, enum.Enum):
    NONE = "none"
    GATEWAY = "gateway"
    SMS = "sms"
    WHATSAPP = "whatsapp"
    EMAIL = "email"


class MsgCategory(str, enum.Enum):
    """TRAI TCCCPR content category.

    These are the categories the regulation actually defines — promotional,
    service, transactional, and (since the Second Amendment, 12 February 2025)
    government, carried in the registered header suffix as -P / -S / -T / -G.

    Note what is *not* here. "service_implicit" and "service_explicit" are
    access-provider DLT-portal terminology, not TCCCPR categories, and an earlier
    version of this file used them. The distinction matters because the two
    vocabularies disagree about time restrictions: under Schedule II only
    **transactional** traffic is exempt from time-band blocking. Service traffic is
    carved out of the promotional preference block, but not out of the time bands.

    Drives the quiet-hour gate. Misclassifying a marketing nudge as transactional
    to dodge the window is exactly the abuse the regulation targets, so
    ``templates.yaml`` pins the category per template and the code cannot override
    it.
    """

    TRANSACTIONAL = "transactional"
    SERVICE = "service"
    PROMOTIONAL = "promotional"
    GOVERNMENT = "government"


class Arm(str, enum.Enum):
    """Experiment assignment. See ``measure`` for why a holdout is mandatory."""

    TREATMENT = "treatment"
    CONTROL = "control"


class Outcome(str, enum.Enum):
    PENDING = "pending"
    RECOVERED = "recovered"
    NOT_RECOVERED = "not_recovered"
    WRITTEN_OFF = "written_off"
