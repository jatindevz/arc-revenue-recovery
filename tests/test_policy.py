"""The decision layer: expected-value arithmetic and the policy's own guarantees.

The claims being tested are the ones a reviewer would push on. That the control
arm is decided before anything is scored. That a gate cannot be outvoted by a
high score. That every choice carries its alternatives. That the engine never
raises, because an exception in this layer silently drops recoverable revenue.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from arc.decide import constraints as C
from arc.decide.policy import CANDIDATES, PolicyEngine
from arc.diagnose.scorer import RecoverabilityScorer
from arc.enums import ActionType, Arm, Channel, FailureClass, LossKind, Retryability

NOW = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)


def engine(settings, scorer=None) -> PolicyEngine:
    return PolicyEngine(settings.policy, settings.templates, scorer)


def gate_ctx(settings, event, diag, **kw) -> C.GateContext:
    return C.GateContext(
        event=event, diagnosis=diag, now=NOW,
        policy=settings.policy, templates=settings.templates, **kw
    )


def treatment_event(settings, make_event, engine_):
    """Find an event id that lands in the treatment arm, so tests are not flaky."""
    for i in range(500):
        event = make_event(event_id=f"pay_t{i:04d}")
        ctx = gate_ctx(settings, event, None)
        from arc.decide.policy import assign_arm

        exp = settings.policy["experiment"]
        if assign_arm(
            event.event_id,
            holdout_fraction=float(exp["holdout_fraction"]),
            salt=str(exp["assignment_salt"]),
        ) is Arm.TREATMENT:
            return event
    raise AssertionError("no treatment-arm event id found")


def control_event(settings, make_event):
    from arc.decide.policy import assign_arm

    exp = settings.policy["experiment"]
    for i in range(500):
        event = make_event(event_id=f"pay_c{i:04d}")
        if assign_arm(
            event.event_id,
            holdout_fraction=float(exp["holdout_fraction"]),
            salt=str(exp["assignment_salt"]),
        ) is Arm.CONTROL:
            return event
    raise AssertionError("no control-arm event id found")


# -- expected value -----------------------------------------------------------
def test_ev_is_discounted_by_contribution_margin(settings, make_event):
    """Recovering ₹1,000 of revenue is worth the margin on it, not ₹1,000.

    An engine that optimises gross revenue will happily spend ₹40 chasing a ₹50
    sale, which is how recovery programmes end up unprofitable.
    """
    eng = engine(settings)
    margin = float(settings.policy["economics"]["margin_rate"])
    event = make_event(amount_paise=1_000_00)
    ev, cost = eng.expected_value(event, uplift=0.5, channel=Channel.GATEWAY)
    channel_cost, annoyance = eng.costs(Channel.GATEWAY)
    assert ev == round(0.5 * 1_000_00 * margin) - channel_cost - annoyance
    assert margin < 1.0, "a margin of 1.0 would mean revenue equals profit"


def test_annoyance_is_priced_so_nudges_are_not_treated_as_free(settings, make_event):
    """The false-positive cost the track bar asks for, expressed in money.

    Without it, the optimiser sends a message whenever uplift is fractionally
    above zero, because an SMS costs a quarter of a rupee.
    """
    eng = engine(settings)
    _, annoyance = eng.costs(Channel.SMS)
    assert annoyance > 0
    channel_cost, _ = eng.costs(Channel.SMS)
    assert annoyance > channel_cost, (
        "the cost of bothering someone should dominate the wire cost, or the "
        "optimiser will spam"
    )


def test_ev_can_be_negative_and_is_not_clamped(settings, make_event):
    eng = engine(settings)
    ev, _ = eng.expected_value(make_event(amount_paise=2_100), uplift=0.001,
                               channel=Channel.WHATSAPP)
    assert ev < 0, "a tiny uplift on a small amount must be able to lose money"


# -- randomisation ------------------------------------------------------------
def test_control_arm_is_decided_before_anything_is_scored(settings, make_event, diagnosis):
    """This ordering is what makes the measured lift causal.

    If a control event could be influenced by a model output — even by being
    scored — the holdout would no longer estimate what would have happened
    without ARC.
    """
    class ExplodingScorer(RecoverabilityScorer):
        def __init__(self):
            super().__init__(None, {})

        @property
        def available(self):
            raise AssertionError("the scorer was consulted for a control-arm event")

    event = control_event(settings, make_event)
    eng = PolicyEngine(settings.policy, settings.templates, ExplodingScorer())
    decision = eng.decide(gate_ctx(settings, event, diagnosis(event_id=event.event_id)))
    assert decision.arm is Arm.CONTROL
    assert decision.action is ActionType.NO_ACTION
    assert decision.reason_code == "holdout_control"


def test_control_events_still_get_a_recorded_reason(settings, make_event, diagnosis):
    """"Nothing happened" is only defensible if the record says why."""
    event = control_event(settings, make_event)
    decision = engine(settings).decide(
        gate_ctx(settings, event, diagnosis(event_id=event.event_id))
    )
    assert decision.explanation
    assert "holdout" in decision.explanation.lower()


# -- gates beat scores --------------------------------------------------------
def test_a_gate_cannot_be_outvoted_by_a_high_score(settings, make_event, diagnosis):
    """If a high predicted uplift could override a compliance rule, the model
    would be setting regulatory policy."""
    class OptimisticScorer(RecoverabilityScorer):
        def __init__(self):
            super().__init__(None, {})

        @property
        def available(self):
            return True

        def predict_uplift(self, event, diagnosis, action):
            return (0.99, 0.99, 0.0)

    event = treatment_event(settings, make_event, None)
    event = replace(event, is_recurring=True, loss_kind=LossKind.MANDATE_DEBIT_FAILED,
                    amount_paise=50_000_00)
    eng = PolicyEngine(settings.policy, settings.templates, OptimisticScorer())
    decision = eng.decide(gate_ctx(settings, event, diagnosis(event_id=event.event_id)))
    assert decision.action is not ActionType.AUTO_RETRY, (
        "a 99% predicted uplift must not unlock a debit the AFA rules forbid"
    )


def test_every_candidate_is_recorded_with_its_ev_and_its_gates(
    settings, make_event, diagnosis
):
    """This is what makes the choice auditable rather than merely asserted.

    A reviewer can see what the alternative was worth and which gate stopped it.
    """
    event = treatment_event(settings, make_event, None)
    diag = diagnosis(FailureClass.INSUFFICIENT_FUNDS, Retryability.RETRY_AFTER_WINDOW,
                     event_id=event.event_id)
    decision = engine(settings).decide(gate_ctx(settings, event, diag))
    considered = decision.considered
    assert len(considered) == len(CANDIDATES[FailureClass.INSUFFICIENT_FUNDS])
    for entry in considered:
        assert {"action", "ev_paise", "uplift", "uplift_source", "allowed", "gate_codes"} <= set(entry)
    assert decision.action.value in {e["action"] for e in considered}


def test_the_chosen_action_is_the_argmax_of_permitted_candidates(
    settings, make_event, diagnosis
):
    event = treatment_event(settings, make_event, None)
    diag = diagnosis(FailureClass.INSUFFICIENT_FUNDS, Retryability.RETRY_AFTER_WINDOW,
                     event_id=event.event_id)
    decision = engine(settings).decide(gate_ctx(settings, event, diag))
    permitted = [e for e in decision.considered if e["allowed"]]
    if permitted and decision.action is not ActionType.NO_ACTION:
        best = max(permitted, key=lambda e: e["ev_paise"])
        assert decision.action.value == best["action"]


def test_no_action_always_names_a_specific_reason(settings, make_event, diagnosis, customer):
    """"We did nothing" with no reason code is indistinguishable from a bug."""
    event = treatment_event(settings, make_event, None)
    cases = [
        gate_ctx(settings, replace(event, amount_paise=1),
                 diagnosis(event_id=event.event_id)),
        gate_ctx(settings, event,
                 diagnosis(FailureClass.MANDATE_INVALID, Retryability.TERMINAL,
                           event_id=event.event_id)),
        gate_ctx(settings, event,
                 diagnosis(FailureClass.UNKNOWN, Retryability.UNKNOWN,
                           needs_human=True, event_id=event.event_id)),
        gate_ctx(settings, event, diagnosis(event_id=event.event_id), kill_switch=True),
    ]
    for ctx in cases:
        decision = engine(settings).decide(ctx)
        assert decision.action in {ActionType.NO_ACTION, ActionType.HUMAN_REVIEW}
        assert decision.reason_code not in {"", "allowed", None}
        assert decision.explanation


def test_uplift_falls_back_to_a_documented_prior_not_an_invented_number(
    settings, make_event, diagnosis
):
    """With no scorer the engine must still be honest about where the number came from."""
    eng = engine(settings, scorer=None)
    uplift, provenance = eng.uplift(
        make_event(), diagnosis(FailureClass.INSUFFICIENT_FUNDS), ActionType.AUTO_RETRY
    )
    assert provenance == "prior"
    configured = settings.policy["priors"]["insufficient_funds"]["auto_retry"]
    assert uplift == pytest.approx(float(configured))


def test_provenance_is_recorded_on_the_decision(settings, make_event, diagnosis):
    event = treatment_event(settings, make_event, None)
    decision = engine(settings).decide(
        gate_ctx(settings, event, diagnosis(event_id=event.event_id))
    )
    assert all(e["uplift_source"] in {"model", "prior"} for e in decision.considered)


# -- scheduling ---------------------------------------------------------------
def test_a_liquidity_retry_is_timed_to_payday_not_to_a_backoff_curve(
    settings, make_event, diagnosis
):
    """Indian retail balances spike on and just after salary credit.

    Re-presenting an insufficient-funds decline 60 minutes later mostly buys a
    second decline.
    """
    eng = engine(settings)
    scheduled = eng.schedule(
        make_event(),
        diagnosis(FailureClass.INSUFFICIENT_FUNDS, Retryability.RETRY_AFTER_WINDOW),
        ActionType.AUTO_RETRY,
        NOW,
    )
    preferred = set(settings.policy["liquidity_retry"]["prefer_days_of_month"])
    min_hours = int(settings.policy["liquidity_retry"]["min_delay_hours"])
    assert scheduled.day in preferred
    assert scheduled >= NOW + timedelta(hours=min_hours)


def test_a_prenotified_debit_is_scheduled_after_the_notice_window(
    settings, make_event, diagnosis
):
    eng = engine(settings)
    hours = int(settings.policy["compliance"]["emandate_prenotify_hours"])
    scheduled = eng.schedule(
        make_event(), diagnosis(), ActionType.PRENOTIFY_THEN_DEBIT, NOW
    )
    assert scheduled >= NOW + timedelta(hours=hours)


def test_backoff_is_jittered_so_retries_do_not_all_hit_the_issuer_at_once(settings, make_event):
    """Fixed retry times cluster load onto the issuer at the same instant as every
    other merchant's cron."""
    from arc.decide.windows import backoff_delay_minutes

    cfg = settings.policy["backoff"]
    lo = backoff_delay_minutes(2, base=float(cfg["base_minutes"]),
                               multiplier=float(cfg["multiplier"]),
                               cap=float(cfg["max_minutes"]),
                               jitter_frac=float(cfg["jitter_frac"]), rand=0.0)
    hi = backoff_delay_minutes(2, base=float(cfg["base_minutes"]),
                               multiplier=float(cfg["multiplier"]),
                               cap=float(cfg["max_minutes"]),
                               jitter_frac=float(cfg["jitter_frac"]), rand=1.0)
    assert lo != hi
    assert backoff_delay_minutes(99, base=60, multiplier=3.0, cap=2880,
                                 jitter_frac=0.0, rand=0.5) <= 2880


# -- robustness ---------------------------------------------------------------
def test_the_engine_never_raises_on_an_unmapped_class(settings, make_event, diagnosis):
    """An exception here silently drops recoverable revenue for that event."""
    for cls in FailureClass:
        diag = diagnosis(cls, Retryability.CUSTOMER_ACTION_REQUIRED)
        decision = engine(settings).decide(gate_ctx(settings, make_event(), diag))
        assert decision.reason_code
        assert decision.policy_version == settings.policy_version


def test_every_failure_class_has_a_candidate_list_or_falls_back_to_review():
    for cls in FailureClass:
        candidates = CANDIDATES.get(cls, [ActionType.HUMAN_REVIEW])
        assert candidates, f"{cls} has an empty candidate list"
