"""Feature extraction for the recoverability model.

Kept in its own module with no sklearn import so that training and serving read
the same code. Feature skew between training and inference is the most common way
a model that scored well offline behaves differently in production, and the only
reliable fix is a single shared implementation.

Feature choices are deliberately conservative:

* No raw customer identifiers, so the model cannot memorise individuals.
* No free text, so a scoring decision cannot be moved by an attacker-controlled
  description string.
* Amount enters as a log, because recovery probability varies with order of
  magnitude, not with rupees.
* Time-of-day and day-of-month are cyclical and encoded as sin/cos pairs; hour 23
  and hour 0 are adjacent, and an integer encoding hides that.
"""

from __future__ import annotations

import math
from datetime import datetime
from zoneinfo import ZoneInfo

from arc.domain import Diagnosis, FailureEvent
from arc.enums import ActionType, FailureClass, Method

IST = ZoneInfo("Asia/Kolkata")

FAILURE_CLASSES = [c.value for c in FailureClass]
METHODS = [m.value for m in Method]
ACTIONS = [a.value for a in ActionType]

FEATURE_NAMES: list[str] = (
    [f"class_{c}" for c in FAILURE_CLASSES]
    + [f"method_{m}" for m in METHODS]
    + [f"action_{a}" for a in ACTIONS]
    + [
        "log_amount",
        "attempt_no",
        "prior_failures_90d",
        "prior_recoveries_90d",
        "prior_recovery_rate",
        "log_tenure_days",
        "log_ltv",
        "is_recurring",
        "is_international",
        "is_card",
        "is_upi",
        "hour_sin",
        "hour_cos",
        "dom_sin",
        "dom_cos",
        "near_payday",
        "diag_confidence",
    ]
)


def _onehot(value: str, vocabulary: list[str]) -> list[float]:
    return [1.0 if value == item else 0.0 for item in vocabulary]


def extract_features(
    event: FailureEvent,
    diagnosis: Diagnosis,
    action: ActionType,
    *,
    at: datetime | None = None,
) -> list[float]:
    when = (at or event.occurred_at).astimezone(IST)
    hour = when.hour + when.minute / 60.0
    dom = when.day

    prior_total = event.customer.prior_failures_90d + event.customer.prior_recoveries_90d
    prior_rate = (
        event.customer.prior_recoveries_90d / prior_total if prior_total else 0.5
    )

    return (
        _onehot(diagnosis.failure_class.value, FAILURE_CLASSES)
        + _onehot(event.method.value, METHODS)
        + _onehot(action.value, ACTIONS)
        + [
            math.log1p(event.amount_paise / 100.0),
            float(min(event.attempt_no, 10)),
            float(min(event.customer.prior_failures_90d, 20)),
            float(min(event.customer.prior_recoveries_90d, 20)),
            prior_rate,
            math.log1p(max(event.customer.tenure_days, 0)),
            math.log1p(max(event.customer.lifetime_value_paise, 0) / 100.0),
            1.0 if event.is_recurring else 0.0,
            1.0 if event.is_international else 0.0,
            1.0 if event.method is Method.CARD else 0.0,
            1.0 if event.method is Method.UPI else 0.0,
            math.sin(2 * math.pi * hour / 24.0),
            math.cos(2 * math.pi * hour / 24.0),
            math.sin(2 * math.pi * dom / 31.0),
            math.cos(2 * math.pi * dom / 31.0),
            # Indian retail balances spike around salary credit. A liquidity
            # decline three days before payday and three days after are very
            # different prospects, and no amount of tree depth recovers that
            # from a raw day-of-month integer.
            1.0 if dom in {1, 2, 3, 4, 5, 25, 26, 27, 28, 29, 30, 31} else 0.0,
            float(diagnosis.confidence),
        ]
    )
