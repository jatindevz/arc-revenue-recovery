"""Record types passed between pipeline stages.

Each stage consumes the previous stage's record and emits its own; nothing
mutates an upstream record in place. That is what makes ``arc replay`` able to
reconstruct a decision from the audit log alone.
"""

from __future__ import annotations

import enum
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from arc.enums import (
    ActionType,
    Arm,
    Channel,
    FailureClass,
    LossKind,
    Method,
    MsgCategory,
    Outcome,
    Retryability,
)


def _plain(value: Any) -> Any:
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


@dataclass(frozen=True, slots=True)
class Customer:
    customer_id: str
    contact_hash: str
    """SHA-256 of the phone number. ARC never stores a raw phone number outside
    the outbox adapter, so a leaked database yields no contactable PII."""
    email_hash: str
    has_sms_consent: bool
    has_whatsapp_consent: bool
    has_promo_consent: bool
    do_not_contact: bool
    prior_failures_90d: int
    prior_recoveries_90d: int
    tenure_days: int
    lifetime_value_paise: int


@dataclass(frozen=True, slots=True)
class FailureEvent:
    """Canonical normalized failure. Output of DETECT.

    ``raw`` retains the untouched gateway payload. Diagnosis reads only the
    normalized fields; ``raw`` exists for audit and for replaying a decision
    against a newer taxonomy version.
    """

    event_id: str
    merchant_id: str
    loss_kind: LossKind
    occurred_at: datetime
    amount_paise: int
    currency: str
    method: Method
    customer: Customer

    error_code: str | None = None
    error_source: str | None = None
    error_step: str | None = None
    error_reason: str | None = None
    error_description: str | None = None

    payment_id: str | None = None
    order_id: str | None = None
    invoice_id: str | None = None
    subscription_id: str | None = None
    token_id: str | None = None

    card_network: str | None = None
    card_type: str | None = None
    card_issuer: str | None = None
    card_last4: str | None = None
    bank: str | None = None
    vpa_handle: str | None = None
    is_international: bool = False

    attempt_no: int = 1
    is_recurring: bool = False
    mandate_max_amount_paise: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {k: _plain(v) for k, v in asdict(self).items()}


@dataclass(frozen=True, slots=True)
class Diagnosis:
    """Output of DIAGNOSE."""

    event_id: str
    failure_class: FailureClass
    retryability: Retryability
    confidence: float
    source: str
    """``taxonomy`` | ``llm`` | ``llm_rejected`` | ``default``. Recorded so the
    evaluation can report what fraction of the batch needed a model call, which
    is the honest measure of how much the LLM is actually carrying."""
    taxonomy_version: str
    rationale: str = ""
    recoverability_p: float | None = None
    """Calibrated P(recovered | no intervention beyond the chosen one). ``None``
    when the scorer is unavailable, which forces the policy engine onto its
    conservative prior rather than letting it invent a number."""
    scorer_version: str | None = None
    llm_tokens: int = 0
    needs_human: bool = False


@dataclass(frozen=True, slots=True)
class Decision:
    """Output of DECIDE. Fully explainable by construction."""

    event_id: str
    arm: Arm
    action: ActionType
    channel: Channel
    scheduled_for: datetime
    expected_value_paise: int
    expected_cost_paise: int
    p_success: float
    reason_code: str
    """Machine-readable *why*, e.g. ``ev_positive``, ``blocked_dnc``,
    ``blocked_quiet_hours``, ``blocked_attempt_cap``. Every suppressed action
    carries one, so a zero-action batch is still explainable."""
    explanation: str
    policy_version: str
    constraints_applied: list[str] = field(default_factory=list)
    considered: list[dict[str, Any]] = field(default_factory=list)
    """Every candidate action with its EV, not just the winner. This is what
    makes the choice auditable rather than merely asserted."""
    template_id: str | None = None
    msg_category: MsgCategory | None = None
    idempotency_key: str = ""

    def to_json(self) -> dict[str, Any]:
        return {k: _plain(v) for k, v in asdict(self).items()}


@dataclass(frozen=True, slots=True)
class ActionResult:
    """Output of EXECUTE."""

    event_id: str
    idempotency_key: str
    action: ActionType
    channel: Channel
    attempted_at: datetime
    ok: bool
    dry_run: bool
    provider_ref: str | None = None
    error: str | None = None
    cost_paise: int = 0
    deduplicated: bool = False


@dataclass(frozen=True, slots=True)
class RecoveryOutcome:
    event_id: str
    arm: Arm
    outcome: Outcome
    recovered_paise: int
    recovered_at: datetime | None
    intervention_cost_paise: int
    attempts_used: int
