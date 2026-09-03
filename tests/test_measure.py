"""Measurement, message rendering, normalisation, and reply understanding.

Grouped because they share one theme: each is a place where it would be easy to
produce a number or a message that looks right and is not.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from arc.enums import Arm
from arc.measure.evaluate import Observation, bootstrap_lift_ci, evaluate, two_proportion_pvalue

NOW = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)


def obs(arm, *, amount=100_00, recovered=False, cost=0, cls="insufficient_funds",
        acted=True, needs_human=False, event_id="e"):
    return Observation(
        event_id=event_id,
        arm=arm,
        amount_paise=amount,
        recovered=recovered,
        recovered_paise=amount if recovered else 0,
        intervention_cost_paise=cost,
        acted=acted,
        failure_class=cls,
        diagnosis_source="reason_exact",
        uplift_source="model",
        needs_human=needs_human,
    )


# -- incrementality -----------------------------------------------------------
def test_incremental_is_net_of_the_control_arms_organic_recovery():
    """The whole point of the holdout.

    Gross recovery counts every payment that would have retried on its own.
    """
    treated = [obs(Arm.TREATMENT, recovered=(i < 40), event_id=f"t{i}") for i in range(100)]
    control = [obs(Arm.CONTROL, recovered=(i < 10), event_id=f"c{i}") for i in range(100)]
    ev = evaluate(treated + control, margin_rate=1.0, bootstrap_iterations=200)

    assert ev.gross_recovered_paise == 40 * 100_00
    assert ev.lift_count_rate == pytest.approx(0.30)
    assert ev.incremental_paise == pytest.approx(0.30 * 100 * 100_00, rel=1e-6)
    assert ev.incremental_paise < ev.gross_recovered_paise


def test_a_negative_lift_is_reported_not_clamped():
    """If the treated arm underperforms, that is the finding.

    Clamping at zero would be the dishonest choice, and it is the one that makes a
    broken policy look merely ineffective.
    """
    treated = [obs(Arm.TREATMENT, recovered=(i < 10), event_id=f"t{i}") for i in range(100)]
    control = [obs(Arm.CONTROL, recovered=(i < 30), event_id=f"c{i}") for i in range(100)]
    ev = evaluate(treated + control, margin_rate=1.0, bootstrap_iterations=200)
    assert ev.lift_count_rate < 0
    assert ev.incremental_paise < 0


def test_wasted_spend_is_derived_from_the_control_rate():
    """The false-positive cost the track bar asks for.

    Control-arm evidence says a fraction of treated customers would have paid
    anyway; the money spent contacting them bought nothing.
    """
    treated = [obs(Arm.TREATMENT, recovered=True, cost=25, event_id=f"t{i}") for i in range(100)]
    control = [obs(Arm.CONTROL, recovered=(i < 20), event_id=f"c{i}") for i in range(100)]
    ev = evaluate(treated + control, margin_rate=1.0, bootstrap_iterations=200)
    assert ev.wasted_intervention_paise == pytest.approx(100 * 25 * 0.20, rel=1e-6)


def test_value_weighting_and_count_weighting_can_disagree():
    """A heavy-tailed amount distribution is why both are reported.

    One big recovery in the control arm can invert the value-weighted verdict while
    the per-payment verdict is unchanged.
    """
    treated = [obs(Arm.TREATMENT, amount=100_00, recovered=(i < 50), event_id=f"t{i}")
               for i in range(100)]
    control = [obs(Arm.CONTROL, amount=100_00, recovered=(i < 10), event_id=f"c{i}")
               for i in range(99)]
    control.append(obs(Arm.CONTROL, amount=100_000_00, recovered=True, event_id="whale"))
    ev = evaluate(treated + control, margin_rate=1.0, bootstrap_iterations=200)
    assert ev.lift_count_rate > 0
    assert ev.lift_value_rate < 0


def test_both_confidence_intervals_are_computed():
    treated = [obs(Arm.TREATMENT, recovered=(i % 3 == 0), event_id=f"t{i}") for i in range(200)]
    control = [obs(Arm.CONTROL, recovered=(i % 8 == 0), event_id=f"c{i}") for i in range(60)]
    ev = evaluate(treated + control, margin_rate=1.0, bootstrap_iterations=400)
    assert ev.lift_ci is not None and ev.lift_count_ci is not None
    for low, high in (ev.lift_ci, ev.lift_count_ci):
        assert low <= high


def test_ci_is_withheld_rather_than_faked_on_a_tiny_sample():
    """A CI computed from twelve events is not evidence; printing one implies it is."""
    tiny = [obs(Arm.TREATMENT, event_id=f"t{i}") for i in range(6)] + [
        obs(Arm.CONTROL, event_id=f"c{i}") for i in range(6)
    ]
    assert bootstrap_lift_ci(tiny, iterations=100) is None
    assert two_proportion_pvalue(3, 6, 1, 6) is None


def test_bootstrap_resamples_within_arm_preserving_arm_sizes():
    """Pooling first would mix two populations and understate the variance."""
    treated = [obs(Arm.TREATMENT, recovered=(i < 80), event_id=f"t{i}") for i in range(160)]
    control = [obs(Arm.CONTROL, recovered=(i < 8), event_id=f"c{i}") for i in range(40)]
    low, high = bootstrap_lift_ci(treated + control, iterations=1000, seed=1, weight="count")
    assert low > 0, "a strong effect on 200 events should exclude zero"
    assert high < 1.0


def test_per_class_buckets_flag_when_they_are_underpowered():
    rows = [obs(Arm.TREATMENT, cls="rare", recovered=True, event_id="t1"),
            obs(Arm.CONTROL, cls="rare", event_id="c1")]
    rows += [obs(Arm.TREATMENT, cls="common", recovered=(i < 20), event_id=f"t{i}")
             for i in range(60)]
    rows += [obs(Arm.CONTROL, cls="common", recovered=(i < 3), event_id=f"c{i}")
             for i in range(30)]
    ev = evaluate(rows, margin_rate=1.0, bootstrap_iterations=200)
    assert ev.by_class["rare"]["underpowered"] is True
    assert ev.by_class["common"]["underpowered"] is False


def test_events_needing_a_human_are_surfaced_as_exceptions_sorted_by_value():
    rows = [obs(Arm.TREATMENT, amount=500_00, needs_human=True, event_id="big"),
            obs(Arm.TREATMENT, amount=20_00, needs_human=True, event_id="small")]
    rows += [obs(Arm.TREATMENT, event_id=f"t{i}") for i in range(30)]
    rows += [obs(Arm.CONTROL, event_id=f"c{i}") for i in range(30)]
    ev = evaluate(rows, margin_rate=1.0, bootstrap_iterations=200)
    assert [e["event_id"] for e in ev.exceptions] == ["big", "small"]


def test_roi_is_none_rather_than_infinite_when_nothing_was_spent():
    rows = [obs(Arm.TREATMENT, recovered=True, cost=0, event_id=f"t{i}") for i in range(30)]
    rows += [obs(Arm.CONTROL, event_id=f"c{i}") for i in range(30)]
    ev = evaluate(rows, margin_rate=0.35, bootstrap_iterations=200)
    assert ev.roi is None


def test_evaluation_serialises_to_json_for_the_api_and_the_report():
    rows = [obs(Arm.TREATMENT, recovered=(i < 10), event_id=f"t{i}") for i in range(40)]
    rows += [obs(Arm.CONTROL, recovered=(i < 2), event_id=f"c{i}") for i in range(40)]
    ev = evaluate(rows, margin_rate=0.35, bootstrap_iterations=200)
    payload = json.dumps(ev.as_dict())
    assert "incremental_recovered_paise" in payload
    assert "lift_count_ci_95" in payload
