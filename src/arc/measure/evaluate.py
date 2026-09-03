"""MEASURE — incremental recovery against a randomised holdout.

This module exists because "we recovered ₹4.2 lakh" is not a claim, it is a
number without a counterfactual. A large share of failed payments recover on their
own: the customer notices, tops up, and retries. Any recovery system that counts
those as its own wins reports a number that would look identical if the system did
nothing at all.

So every eligible failure is hash-assigned to treatment or a control holdout that
receives no intervention, and the headline figure is the **difference**:

    incremental value rate = recovered_value_rate(treated) - recovered_value_rate(control)
    incremental money      = incremental value rate x total exposed value (treated)

Reported with a bootstrap confidence interval, because a point estimate on a few
hundred events can easily be noise, and a two-proportion test so the reader can
see whether the lift is distinguishable from zero at all.

Everything here is deterministic arithmetic. No model is involved in measuring the
model.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Any, Sequence

from arc.enums import Arm, Outcome


@dataclass(frozen=True)
class Observation:
    """One event's exposure and result, as measured."""

    event_id: str
    arm: Arm
    amount_paise: int
    recovered: bool
    recovered_paise: int
    intervention_cost_paise: int
    acted: bool
    failure_class: str
    diagnosis_source: str
    uplift_source: str
    needs_human: bool


@dataclass
class ArmStats:
    n: int = 0
    recovered_n: int = 0
    exposed_paise: int = 0
    recovered_paise: int = 0
    cost_paise: int = 0

    @property
    def count_rate(self) -> float:
        return self.recovered_n / self.n if self.n else 0.0

    @property
    def value_rate(self) -> float:
        """Value-weighted recovery rate.

        The value-weighted rate, not the count rate, is what money follows.
        Recovering 40% of failures is worth very little if they are the ₹50 ones.
        """
        return self.recovered_paise / self.exposed_paise if self.exposed_paise else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "n": self.n,
            "recovered_n": self.recovered_n,
            "count_rate": round(self.count_rate, 4),
            "exposed_paise": self.exposed_paise,
            "recovered_paise": self.recovered_paise,
            "value_rate": round(self.value_rate, 4),
            "cost_paise": self.cost_paise,
        }


def summarize_arm(observations: Sequence[Observation], arm: Arm) -> ArmStats:
    stats = ArmStats()
    for obs in observations:
        if obs.arm is not arm:
            continue
        stats.n += 1
        stats.exposed_paise += obs.amount_paise
        stats.cost_paise += obs.intervention_cost_paise
        if obs.recovered:
            stats.recovered_n += 1
            stats.recovered_paise += obs.recovered_paise
    return stats


def two_proportion_pvalue(a_success: int, a_n: int, b_success: int, b_n: int) -> float | None:
    """Two-sided p-value for a difference in proportions, normal approximation.

    Returned so the reader can judge whether a reported lift is separable from
    noise. ``None`` when the sample is too small for the approximation to mean
    anything, which is more honest than printing a number that is not valid.
    """
    if a_n < 10 or b_n < 10:
        return None
    p_pooled = (a_success + b_success) / (a_n + b_n)
    if p_pooled in (0.0, 1.0):
        return None
    se = math.sqrt(p_pooled * (1 - p_pooled) * (1 / a_n + 1 / b_n))
    if se == 0:
        return None
    z = ((a_success / a_n) - (b_success / b_n)) / se
    # Two-sided tail of the standard normal via erfc.
    return math.erfc(abs(z) / math.sqrt(2))


def bootstrap_lift_ci(
    observations: Sequence[Observation],
    *,
    iterations: int = 2000,
    confidence: float = 0.95,
    seed: int = 20260903,
    weight: str = "value",
) -> tuple[float, float] | None:
    """Percentile bootstrap CI for the lift, either value-weighted or count-based.

    Resamples **within arm** so each replicate preserves the original arm sizes;
    pooling first would mix the two populations and understate the variance.

    Both weightings are reported because they answer different questions and, at
    realistic batch sizes, they disagree. Count lift asks "does intervening make a
    payment more likely to recover" and its CI is tight. Value lift asks "how much
    money does that convert to" and its CI is wide, because a heavy-tailed amount
    distribution means a single large recovery moves the estimate. Showing only the
    count CI would overstate confidence in the rupee figure; showing only the value
    CI would hide a real effect.
    """
    treated = [o for o in observations if o.arm is Arm.TREATMENT]
    control = [o for o in observations if o.arm is Arm.CONTROL]
    if len(treated) < 20 or len(control) < 20:
        return None

    rng = random.Random(seed)
    lifts: list[float] = []
    for _ in range(iterations):
        t_sample = [treated[rng.randrange(len(treated))] for _ in range(len(treated))]
        c_sample = [control[rng.randrange(len(control))] for _ in range(len(control))]
        if weight == "count":
            t_rate = sum(o.recovered for o in t_sample) / len(t_sample)
            c_rate = sum(o.recovered for o in c_sample) / len(c_sample)
        else:
            t_exposed = sum(o.amount_paise for o in t_sample)
            c_exposed = sum(o.amount_paise for o in c_sample)
            if not t_exposed or not c_exposed:
                continue
            t_rate = sum(o.recovered_paise for o in t_sample) / t_exposed
            c_rate = sum(o.recovered_paise for o in c_sample) / c_exposed
        lifts.append(t_rate - c_rate)

    if len(lifts) < iterations // 2:
        return None
    lifts.sort()
    alpha = (1 - confidence) / 2
    low = lifts[int(alpha * len(lifts))]
    high = lifts[min(len(lifts) - 1, int((1 - alpha) * len(lifts)))]
    return low, high


@dataclass
class Evaluation:
    treatment: ArmStats
    control: ArmStats
    lift_value_rate: float
    lift_count_rate: float
    lift_ci: tuple[float, float] | None
    lift_count_ci: tuple[float, float] | None
    p_value: float | None
    incremental_paise: int
    gross_recovered_paise: int
    intervention_cost_paise: int
    margin_rate: float
    net_margin_paise: int
    roi: float | None
    wasted_intervention_paise: int
    actions_taken: int
    exceptions: list[dict[str, Any]] = field(default_factory=list)
    by_class: dict[str, dict[str, Any]] = field(default_factory=dict)
    diagnosis_sources: dict[str, int] = field(default_factory=dict)
    uplift_sources: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "treatment": self.treatment.as_dict(),
            "control": self.control.as_dict(),
            "lift_value_rate": round(self.lift_value_rate, 4),
            "lift_count_rate": round(self.lift_count_rate, 4),
            "lift_ci_95": [round(x, 4) for x in self.lift_ci] if self.lift_ci else None,
            "lift_count_ci_95": (
                [round(x, 4) for x in self.lift_count_ci] if self.lift_count_ci else None
            ),
            "p_value": round(self.p_value, 4) if self.p_value is not None else None,
            "gross_recovered_paise": self.gross_recovered_paise,
            "incremental_recovered_paise": self.incremental_paise,
            "intervention_cost_paise": self.intervention_cost_paise,
            "margin_rate": self.margin_rate,
            "net_margin_paise": self.net_margin_paise,
            "roi": round(self.roi, 2) if self.roi is not None else None,
            "wasted_intervention_paise": self.wasted_intervention_paise,
            "actions_taken": self.actions_taken,
            "exception_count": len(self.exceptions),
            "diagnosis_sources": self.diagnosis_sources,
            "uplift_sources": self.uplift_sources,
            "by_class": self.by_class,
        }


def evaluate(
    observations: Sequence[Observation],
    *,
    margin_rate: float,
    bootstrap_iterations: int = 2000,
    confidence: float = 0.95,
    seed: int = 20260903,
) -> Evaluation:
    treatment = summarize_arm(observations, Arm.TREATMENT)
    control = summarize_arm(observations, Arm.CONTROL)

    lift_value = treatment.value_rate - control.value_rate
    lift_count = treatment.count_rate - control.count_rate

    # Incremental money: apply the lift in value-rate to the value ARC actually
    # exposed itself to. Deliberately allowed to go negative — if the treated arm
    # underperforms the control, that is the finding, and clamping it at zero
    # would be the dishonest choice.
    incremental = int(round(lift_value * treatment.exposed_paise))

    cost = treatment.cost_paise + control.cost_paise
    net_margin = int(round(incremental * margin_rate)) - cost
    roi = (net_margin / cost) if cost else None

    # False-positive cost, the figure the track bar asks for. Control-arm evidence
    # says a fraction `control.count_rate` of treated events would have recovered
    # without us; the money spent contacting them bought nothing.
    acted = [o for o in observations if o.arm is Arm.TREATMENT and o.acted]
    wasted = int(round(sum(o.intervention_cost_paise for o in acted) * control.count_rate))

    by_class: dict[str, dict[str, Any]] = {}
    for obs in observations:
        bucket = by_class.setdefault(
            obs.failure_class,
            {"n": 0, "treated_n": 0, "treated_recovered": 0, "control_n": 0,
             "control_recovered": 0, "exposed_paise": 0, "recovered_paise": 0},
        )
        bucket["n"] += 1
        bucket["exposed_paise"] += obs.amount_paise
        bucket["recovered_paise"] += obs.recovered_paise
        if obs.arm is Arm.TREATMENT:
            bucket["treated_n"] += 1
            bucket["treated_recovered"] += int(obs.recovered)
        else:
            bucket["control_n"] += 1
            bucket["control_recovered"] += int(obs.recovered)
    for bucket in by_class.values():
        t_rate = bucket["treated_recovered"] / bucket["treated_n"] if bucket["treated_n"] else 0.0
        c_rate = bucket["control_recovered"] / bucket["control_n"] if bucket["control_n"] else 0.0
        bucket["treated_rate"] = round(t_rate, 4)
        bucket["control_rate"] = round(c_rate, 4)
        bucket["lift"] = round(t_rate - c_rate, 4)
        # A per-class lift computed from a handful of control events is not
        # evidence. Flagged rather than omitted so the reader can see why.
        bucket["underpowered"] = bucket["control_n"] < 10 or bucket["treated_n"] < 10

    diagnosis_sources: dict[str, int] = {}
    uplift_sources: dict[str, int] = {}
    for obs in observations:
        diagnosis_sources[obs.diagnosis_source] = diagnosis_sources.get(obs.diagnosis_source, 0) + 1
        uplift_sources[obs.uplift_source] = uplift_sources.get(obs.uplift_source, 0) + 1

    exceptions = [
        {
            "event_id": obs.event_id,
            "failure_class": obs.failure_class,
            "amount_paise": obs.amount_paise,
            "diagnosis_source": obs.diagnosis_source,
            "reason": "diagnosis unresolved; requires human review",
        }
        for obs in observations
        if obs.needs_human
    ]
    exceptions.sort(key=lambda item: item["amount_paise"], reverse=True)

    return Evaluation(
        treatment=treatment,
        control=control,
        lift_value_rate=lift_value,
        lift_count_rate=lift_count,
        lift_ci=bootstrap_lift_ci(
            observations, iterations=bootstrap_iterations, confidence=confidence, seed=seed,
            weight="value",
        ),
        lift_count_ci=bootstrap_lift_ci(
            observations, iterations=bootstrap_iterations, confidence=confidence, seed=seed,
            weight="count",
        ),
        p_value=two_proportion_pvalue(
            treatment.recovered_n, treatment.n, control.recovered_n, control.n
        ),
        incremental_paise=incremental,
        gross_recovered_paise=treatment.recovered_paise,
        intervention_cost_paise=cost,
        margin_rate=margin_rate,
        net_margin_paise=net_margin,
        roi=roi,
        wasted_intervention_paise=wasted,
        actions_taken=len(acted),
        exceptions=exceptions,
        by_class=by_class,
        diagnosis_sources=diagnosis_sources,
        uplift_sources=uplift_sources,
    )
