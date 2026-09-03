"""Historical training-data generation with randomised action assignment.

The randomisation is the methodological point, not an implementation detail.

An uplift model estimates ``P(recover | action) - P(recover | no action)``. That
difference is only identifiable if the action taken is statistically independent of
the event's features. Historical data from a previous rule-based policy does not
satisfy that: the old policy chose to nudge exactly the cases it thought were
recoverable, so the observed "nudged customers recover more" is that policy's
targeting, not the nudge's effect. Fitting on it produces a model that confidently
recommends whatever the old policy already did.

So the history here comes from a randomised exploration period: the action is drawn
uniformly from the actions coherent for that failure class, plus ``no_action``. That
is a real cost a merchant pays to get an unbiased model — an explicit exploration
budget — and it is the honest answer to "where did your training labels come from".

Outcomes are drawn from the same ``SIM_RECOVERY`` ground truth the gateway uses, so
the environment is internally consistent and the scorer's learned probabilities can
be checked against the truth it was never shown.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from typing import Any

from arc.decide.policy import CANDIDATES
from arc.diagnose.features import extract_features
from arc.diagnose.taxonomy import TaxonomyMatcher, diagnose_deterministic
from arc.diagnose.train import TrainingRow
from arc.domain import Customer, FailureEvent
from arc.enums import ActionType, FailureClass
from arc.execute.gateway import SIM_RECOVERY
from arc.simulate.generator import GeneratorConfig, generate_batch

# How much each action multiplies the base recovery probability. These are the
# environment's true causal effects; the model must recover them from outcomes.
#
# Note that several are 1.0 — the action genuinely does nothing for that cause.
# A nudge cannot un-expire a card. Those zeros are what a well-fit uplift model has
# to learn in order to stop spending money on them, and they are why the evaluation
# can distinguish a targeting policy from a spray-everything policy.
ACTION_EFFECT: dict[tuple[FailureClass, ActionType], float] = {
    (FailureClass.INSUFFICIENT_FUNDS, ActionType.PRENOTIFY_THEN_DEBIT): 2.05,
    (FailureClass.INSUFFICIENT_FUNDS, ActionType.AUTO_RETRY): 1.48,
    (FailureClass.INSUFFICIENT_FUNDS, ActionType.NUDGE_WITH_PAYMENT_LINK): 1.32,
    (FailureClass.LIMIT_EXCEEDED, ActionType.PRENOTIFY_THEN_DEBIT): 1.72,
    (FailureClass.LIMIT_EXCEEDED, ActionType.AUTO_RETRY): 1.30,
    (FailureClass.LIMIT_EXCEEDED, ActionType.OFFER_ALT_METHOD): 1.60,
    (FailureClass.GATEWAY_TECHNICAL, ActionType.AUTO_RETRY): 1.34,
    (FailureClass.GATEWAY_TECHNICAL, ActionType.NUDGE_WITH_PAYMENT_LINK): 1.06,
    (FailureClass.ISSUER_OR_PSP_DOWN, ActionType.RETRY_AFTER_DOWNTIME): 3.10,
    (FailureClass.ISSUER_OR_PSP_DOWN, ActionType.AUTO_RETRY): 1.05,
    (FailureClass.ISSUER_DECLINED_SOFT, ActionType.AUTO_RETRY): 1.38,
    (FailureClass.ISSUER_DECLINED_SOFT, ActionType.PRENOTIFY_THEN_DEBIT): 1.30,
    (FailureClass.ISSUER_DECLINED_SOFT, ActionType.NUDGE_WITH_PAYMENT_LINK): 1.14,
    (FailureClass.AUTH_NOT_COMPLETED, ActionType.NUDGE_WITH_PAYMENT_LINK): 4.20,
    (FailureClass.AUTH_NOT_COMPLETED, ActionType.OFFER_ALT_METHOD): 3.10,
    (FailureClass.CUSTOMER_ABANDONED, ActionType.NUDGE_WITH_PAYMENT_LINK): 4.60,
    (FailureClass.CUSTOMER_ABANDONED, ActionType.OFFER_ALT_METHOD): 2.90,
    (FailureClass.INSTRUMENT_EXPIRED, ActionType.NUDGE_UPDATE_INSTRUMENT): 1.0,
    (FailureClass.INSTRUMENT_INVALID, ActionType.NUDGE_UPDATE_INSTRUMENT): 1.0,
    (FailureClass.INSTRUMENT_BLOCKED, ActionType.NUDGE_UPDATE_INSTRUMENT): 1.0,
    (FailureClass.INSTRUMENT_BLOCKED, ActionType.OFFER_ALT_METHOD): 1.0,
    (FailureClass.ISSUER_DECLINED_HARD, ActionType.OFFER_ALT_METHOD): 1.0,
    (FailureClass.RECURRING_NOT_SUPPORTED, ActionType.NUDGE_UPDATE_INSTRUMENT): 1.0,
}

# Instrument-replacement nudges do work, but through a slower path: the customer
# adds a new card and pays days later. Modelled as a flat additive probability
# rather than a multiplier, because the base rate for these classes is zero and any
# multiplier of zero is still zero.
INSTRUMENT_NUDGE_ABSOLUTE = {
    (FailureClass.INSTRUMENT_EXPIRED, ActionType.NUDGE_UPDATE_INSTRUMENT): 0.17,
    (FailureClass.INSTRUMENT_INVALID, ActionType.NUDGE_UPDATE_INSTRUMENT): 0.13,
    (FailureClass.INSTRUMENT_BLOCKED, ActionType.NUDGE_UPDATE_INSTRUMENT): 0.07,
    (FailureClass.INSTRUMENT_BLOCKED, ActionType.OFFER_ALT_METHOD): 0.14,
    (FailureClass.ISSUER_DECLINED_HARD, ActionType.OFFER_ALT_METHOD): 0.15,
    (FailureClass.RECURRING_NOT_SUPPORTED, ActionType.NUDGE_UPDATE_INSTRUMENT): 0.11,
}


def true_recovery_probability(
    failure_class: FailureClass,
    action: ActionType,
    *,
    customer: Customer,
    amount_paise: int,
) -> float:
    """Ground-truth P(recovered) for the simulated environment.

    Includes two covariate effects so the model has something real to learn beyond
    the class average: a customer who has recovered before is more likely to recover
    again, and very large amounts are harder to recover. Without covariate structure
    the model could not beat a lookup table, and the AUC would be meaningless.
    """
    base = SIM_RECOVERY.get(failure_class, 0.05)

    absolute = INSTRUMENT_NUDGE_ABSOLUTE.get((failure_class, action))
    if absolute is not None:
        probability = base + absolute
    else:
        probability = base * ACTION_EFFECT.get((failure_class, action), 1.0)

    prior_total = customer.prior_failures_90d + customer.prior_recoveries_90d
    if prior_total:
        history = customer.prior_recoveries_90d / prior_total
        probability *= 0.72 + 0.56 * history
    if amount_paise > 1_000_000:
        probability *= 0.80
    if customer.tenure_days > 365:
        probability *= 1.10

    return max(0.0, min(0.97, probability))


def build_training_rows(
    taxonomy: dict[str, Any],
    *,
    n_events: int = 4000,
    seed: int = 20260903,
    history_days: int = 90,
) -> list[TrainingRow]:
    """Generate a randomised-exploration history and return model-ready rows."""
    from arc.detect.normalize import normalize

    matcher = TaxonomyMatcher(taxonomy)
    rng = random.Random(seed + 991)
    anchor = datetime.now(timezone.utc) - timedelta(days=history_days)

    config = GeneratorConfig(seed=seed + 313, n_customers=900)
    webhooks, customers = generate_batch(
        config, n_events=n_events, window_hours=history_days * 24, now=anchor
    )
    profiles = {c["customer_id"]: c for c in customers}

    rows: list[TrainingRow] = []
    for webhook in webhooks:
        entity = webhook["payload"]["payment"]["entity"]
        event = normalize(
            webhook,
            merchant_id=webhook.get("account_id", "acc_hist"),
            profile=profiles.get(entity.get("customer_id")),
        )
        diagnosis = diagnose_deterministic(matcher, event)
        if diagnosis.failure_class is FailureClass.UNKNOWN:
            # An undiagnosed event never reaches the policy engine in production,
            # so including it here would train the model on a population it will
            # never score.
            continue

        # Randomised assignment: uniform over the coherent actions plus no_action.
        arms = [ActionType.NO_ACTION] + list(CANDIDATES.get(diagnosis.failure_class, []))
        action = arms[rng.randrange(len(arms))]

        probability = true_recovery_probability(
            diagnosis.failure_class,
            action,
            customer=event.customer,
            amount_paise=event.amount_paise,
        )
        label = 1 if rng.random() < probability else 0
        rows.append(
            TrainingRow(
                features=extract_features(event, diagnosis, action),
                label=label,
                occurred_at=event.occurred_at.isoformat(),
            )
        )
    return rows
