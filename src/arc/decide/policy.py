"""DECIDE — the policy engine. Deterministic, and deliberately so.

This is the module that chooses whether to take money from a customer's account,
and it contains no model call. Given a diagnosis, a calibrated probability and a
set of constraints, the choice of action is arithmetic:

    EV(action) = uplift(action) x amount x margin_rate
                 - channel_cost(action)
                 - annoyance_cost(action)

pick argmax EV, subject to every hard gate passing, subject to EV > floor.

**Why not let an LLM decide.** Three reasons, in order of how much they matter.
It is not auditable — "the model judged this recoverable" is not an answer a
finance team can accept for a debit against a customer account. It is not
testable — the same input can produce different actions across runs, so a
regression suite cannot pin behaviour. And it is not necessary — the inputs are
already numbers, and the decision is a comparison between numbers. An LLM here
would be a slower, more expensive, less reliable ``max()``.

**Uplift, not response probability.** EV uses the *incremental* probability from
the scorer, so an action only earns its cost by changing the outcome. Optimising
raw response probability spends the budget on customers who were going to pay
anyway and then books their payments as recovered revenue, which is the standard
way these systems flatter themselves.

**The holdout is enforced here.** A control-arm event is assigned ``NO_ACTION``
before any scoring, and the reason code says so. Measurement integrity cannot be
left to the reporting layer, because by then the intervention has happened.
"""

from __future__ import annotations

import hashlib
import random
from datetime import datetime, timedelta
from typing import Any

from arc.decide import constraints as C
from arc.decide.windows import backoff_delay_minutes, next_preferred_day
from arc.diagnose.scorer import RecoverabilityScorer
from arc.domain import Decision, Diagnosis, FailureEvent
from arc.enums import ActionType, Arm, Channel, FailureClass, MsgCategory, Retryability

ACTION_CHANNEL: dict[ActionType, Channel] = {
    ActionType.NO_ACTION: Channel.NONE,
    ActionType.HUMAN_REVIEW: Channel.NONE,
    ActionType.AUTO_RETRY: Channel.GATEWAY,
    ActionType.RETRY_AFTER_DOWNTIME: Channel.GATEWAY,
    ActionType.PRENOTIFY_THEN_DEBIT: Channel.SMS,
    ActionType.NUDGE_WITH_PAYMENT_LINK: Channel.SMS,
    ActionType.NUDGE_UPDATE_INSTRUMENT: Channel.SMS,
    ActionType.OFFER_ALT_METHOD: Channel.WHATSAPP,
}

# Which actions are even coherent for a given root cause. This is a hand-written
# table because the mapping is domain knowledge with hard edges, not a pattern to
# be learned: no probability estimate should ever be able to conclude that
# re-debiting an expired card is worth trying.
CANDIDATES: dict[FailureClass, list[ActionType]] = {
    FailureClass.INSUFFICIENT_FUNDS: [
        ActionType.PRENOTIFY_THEN_DEBIT, ActionType.AUTO_RETRY, ActionType.NUDGE_WITH_PAYMENT_LINK,
    ],
    FailureClass.ISSUER_DECLINED_SOFT: [
        ActionType.AUTO_RETRY, ActionType.PRENOTIFY_THEN_DEBIT, ActionType.NUDGE_WITH_PAYMENT_LINK,
    ],
    FailureClass.ISSUER_DECLINED_HARD: [
        ActionType.OFFER_ALT_METHOD, ActionType.NUDGE_UPDATE_INSTRUMENT,
    ],
    FailureClass.ISSUER_OR_PSP_DOWN: [
        ActionType.RETRY_AFTER_DOWNTIME, ActionType.AUTO_RETRY,
    ],
    FailureClass.GATEWAY_TECHNICAL: [
        ActionType.AUTO_RETRY, ActionType.NUDGE_WITH_PAYMENT_LINK,
    ],
    FailureClass.AUTH_NOT_COMPLETED: [
        ActionType.NUDGE_WITH_PAYMENT_LINK, ActionType.OFFER_ALT_METHOD,
    ],
    FailureClass.CUSTOMER_ABANDONED: [
        ActionType.NUDGE_WITH_PAYMENT_LINK, ActionType.OFFER_ALT_METHOD,
    ],
    FailureClass.INSTRUMENT_INVALID: [ActionType.NUDGE_UPDATE_INSTRUMENT],
    FailureClass.INSTRUMENT_EXPIRED: [ActionType.NUDGE_UPDATE_INSTRUMENT],
    FailureClass.INSTRUMENT_BLOCKED: [
        ActionType.NUDGE_UPDATE_INSTRUMENT, ActionType.OFFER_ALT_METHOD,
    ],
    FailureClass.LIMIT_EXCEEDED: [
        ActionType.PRENOTIFY_THEN_DEBIT, ActionType.AUTO_RETRY, ActionType.OFFER_ALT_METHOD,
    ],
    FailureClass.RECURRING_NOT_SUPPORTED: [ActionType.NUDGE_UPDATE_INSTRUMENT],
    FailureClass.RISK_BLOCKED: [ActionType.HUMAN_REVIEW],
    FailureClass.MANDATE_INVALID: [ActionType.HUMAN_REVIEW],
    FailureClass.MERCHANT_CONFIG: [ActionType.HUMAN_REVIEW],
    FailureClass.UNKNOWN: [ActionType.HUMAN_REVIEW],
}


def assign_arm(event_id: str, *, holdout_fraction: float, salt: str) -> Arm:
    """Deterministic treatment/control assignment.

    Hash-based rather than a random draw so that a rerun reproduces the identical
    split. That matters twice: the evaluation is reproducible by a reviewer, and
    an event that arrives again after a crash lands in the same arm instead of
    quietly contaminating the experiment.
    """
    if holdout_fraction <= 0:
        return Arm.TREATMENT
    digest = hashlib.sha256(f"{salt}:{event_id}".encode()).digest()
    draw = int.from_bytes(digest[:8], "big") / float(1 << 64)
    return Arm.CONTROL if draw < holdout_fraction else Arm.TREATMENT


def idempotency_key(event_id: str, action: ActionType, attempt_no: int) -> str:
    """Stable key for an (event, action, attempt) triple.

    Derived rather than random so a retry after a crash computes the same key and
    the database's unique index suppresses the duplicate. A UUID here would make
    every retry look like a new action, which is how customers end up debited
    twice for one failure.
    """
    raw = f"{event_id}|{action.value}|{attempt_no}"
    return f"arc_{hashlib.sha256(raw.encode()).hexdigest()[:24]}"


class PolicyEngine:
    def __init__(
        self,
        policy: dict[str, Any],
        templates: dict[str, Any],
        scorer: RecoverabilityScorer | None = None,
        *,
        rng: random.Random | None = None,
    ) -> None:
        self.policy = policy
        self.templates = templates
        self.scorer = scorer
        self.rng = rng or random.Random(20260903)
        self.version = str(policy.get("version", "unknown"))

    # -- probability ---------------------------------------------------------
    def uplift(
        self, event: FailureEvent, diagnosis: Diagnosis, action: ActionType
    ) -> tuple[float, str]:
        """Incremental success probability for an action, and its provenance.

        Falls back to a per-class prior from config when the model is unavailable
        or fails. The prior is a documented constant, not an invented number, and
        the provenance string is recorded on the decision so the evaluation can
        report how many decisions rested on a model versus a prior.
        """
        if self.scorer is not None and self.scorer.available:
            result = self.scorer.predict_uplift(event, diagnosis, action)
            if result is not None:
                return result[0], "model"
        priors = self.policy.get("priors") or {}
        by_class = priors.get(diagnosis.failure_class.value) or {}
        prior = by_class.get(action.value, priors.get("default", {}).get(action.value, 0.0))
        return float(prior), "prior"

    # -- economics -----------------------------------------------------------
    def costs(self, channel: Channel) -> tuple[int, int]:
        channel_costs = self.policy.get("channel_cost_paise") or {}
        annoyance = self.policy.get("annoyance_cost_paise") or {}
        return int(channel_costs.get(channel.value, 0)), int(annoyance.get(channel.value, 0))

    def expected_value(
        self, event: FailureEvent, uplift: float, channel: Channel
    ) -> tuple[int, int]:
        """Return ``(ev_paise, cost_paise)``.

        Gross recovery is discounted by ``margin_rate`` because recovering ₹1,000
        of revenue is worth the contribution margin on it, not ₹1,000. A recovery
        engine optimising gross revenue will happily spend ₹40 chasing a ₹50 sale.
        """
        economics = self.policy.get("economics") or {}
        margin = float(economics.get("margin_rate", 1.0))
        channel_cost, annoyance_cost = self.costs(channel)
        gross = uplift * event.amount_paise * margin
        return int(round(gross - channel_cost - annoyance_cost)), channel_cost

    # -- scheduling ----------------------------------------------------------
    def schedule(
        self, event: FailureEvent, diagnosis: Diagnosis, action: ActionType, now: datetime
    ) -> datetime:
        """When to run the chosen action.

        Three distinct timing regimes, because "wait a bit and retry" is wrong for
        two of them:

        * liquidity failures are timed to salary credit, not to a backoff curve;
        * recurring debits must clear the pre-debit notice window first;
        * everything else uses jittered exponential backoff.
        """
        if action in {ActionType.NO_ACTION, ActionType.HUMAN_REVIEW}:
            return now

        if action is ActionType.PRENOTIFY_THEN_DEBIT:
            notice_hours = int(self.policy.get("compliance", {}).get("emandate_prenotify_hours", 24))
            return now + timedelta(hours=notice_hours)

        if diagnosis.failure_class is FailureClass.INSUFFICIENT_FUNDS and action is ActionType.AUTO_RETRY:
            liquidity = self.policy.get("liquidity_retry") or {}
            return next_preferred_day(
                now,
                list(liquidity.get("prefer_days_of_month") or []),
                min_hours=int(liquidity.get("min_delay_hours", 20)),
                max_hours=int(liquidity.get("max_delay_hours", 240)),
            )

        backoff = self.policy.get("backoff") or {}
        minutes = backoff_delay_minutes(
            event.attempt_no,
            base=float(backoff.get("base_minutes", 60)),
            multiplier=float(backoff.get("multiplier", 3.0)),
            cap=float(backoff.get("max_minutes", 2880)),
            jitter_frac=float(backoff.get("jitter_frac", 0.2)),
            rand=self.rng.random(),
        )
        return now + timedelta(minutes=minutes)

    # -- the decision --------------------------------------------------------
    def decide(self, ctx: C.GateContext) -> Decision:
        """Choose one action for one event. Never raises; always explains itself."""
        event, diagnosis, now = ctx.event, ctx.diagnosis, ctx.now
        experiment = self.policy.get("experiment") or {}
        arm = assign_arm(
            event.event_id,
            holdout_fraction=float(experiment.get("holdout_fraction", 0.0)),
            salt=str(experiment.get("assignment_salt", "arc")),
        )

        if arm is Arm.CONTROL:
            # Assigned before scoring so no control event can be influenced by a
            # model output. This is what makes the measured lift causal.
            return self._no_action(
                ctx, arm, "holdout_control",
                "assigned to randomised holdout; no intervention by design",
            )

        candidates = CANDIDATES.get(diagnosis.failure_class, [ActionType.HUMAN_REVIEW])
        considered: list[dict[str, Any]] = []
        best: tuple[int, ActionType, Channel, datetime, float, C.GateResult] | None = None
        min_ev = int((self.policy.get("economics") or {}).get("min_ev_paise", 0))

        for action in candidates:
            channel = ACTION_CHANNEL[action]
            gate = C.evaluate(ctx, action, channel)
            uplift, provenance = self.uplift(event, diagnosis, action)
            ev, cost = self.expected_value(event, uplift, channel)
            scheduled = max(self.schedule(event, diagnosis, action, now), gate.earliest)
            # The gates judged "now". This re-projects the *scheduled* time into the
            # permitted window, because a deferral computed at decision time says
            # nothing about whether decision-time-plus-24-hours is inside it.
            scheduled = C.enforce_send_window(ctx, action, channel, scheduled)

            considered.append(
                {
                    "action": action.value,
                    "channel": channel.value,
                    "uplift": round(uplift, 4),
                    "uplift_source": provenance,
                    "ev_paise": ev,
                    "cost_paise": cost,
                    "allowed": gate.allowed,
                    "gate_codes": gate.codes,
                    "scheduled_for": scheduled.isoformat(),
                }
            )
            if not gate.allowed or ev < min_ev:
                continue
            if best is None or ev > best[0]:
                best = (ev, action, channel, scheduled, uplift, gate)

        if best is None:
            # Nothing passed. The reason code names the specific obstacle rather
            # than a generic "skipped", which is what makes a zero-action batch
            # defensible instead of suspicious.
            blocked_codes = [c for entry in considered for c in entry["gate_codes"]]
            reason = blocked_codes[0] if blocked_codes else "ev_below_floor"
            detail = (
                "no candidate action cleared both the compliance gates and the "
                f"expected-value floor of {min_ev}p"
            )
            return self._no_action(ctx, arm, reason, detail, considered=considered)

        ev, action, channel, scheduled, uplift, gate = best
        template_id, spec = C.template_for(ctx, action)
        category = None
        if spec:
            try:
                category = MsgCategory(spec.get("category", "transactional"))
            except ValueError:
                category = MsgCategory.PROMOTIONAL

        _, cost = self.expected_value(event, uplift, channel)
        return Decision(
            event_id=event.event_id,
            arm=arm,
            action=action,
            channel=channel,
            scheduled_for=scheduled,
            expected_value_paise=ev,
            expected_cost_paise=cost,
            p_success=round(uplift, 4),
            reason_code="ev_positive",
            explanation=(
                f"{diagnosis.failure_class.value} (via {diagnosis.source}, "
                f"confidence {diagnosis.confidence:.2f}); chose {action.value} on "
                f"{channel.value} with uplift {uplift:.3f} on "
                f"{event.amount_paise / 100:.2f} INR -> EV {ev / 100:.2f} INR; "
                f"scheduled {scheduled.isoformat()}"
            ),
            policy_version=self.version,
            constraints_applied=gate.codes,
            considered=considered,
            template_id=template_id,
            msg_category=category,
            idempotency_key=idempotency_key(event.event_id, action, event.attempt_no),
        )

    def _no_action(
        self,
        ctx: C.GateContext,
        arm: Arm,
        reason_code: str,
        detail: str,
        *,
        considered: list[dict[str, Any]] | None = None,
    ) -> Decision:
        action = (
            ActionType.HUMAN_REVIEW
            if ctx.diagnosis.needs_human or ctx.diagnosis.failure_class is FailureClass.UNKNOWN
            else ActionType.NO_ACTION
        )
        if arm is Arm.CONTROL:
            action = ActionType.NO_ACTION
        return Decision(
            event_id=ctx.event.event_id,
            arm=arm,
            action=action,
            channel=Channel.NONE,
            scheduled_for=ctx.now,
            expected_value_paise=0,
            expected_cost_paise=0,
            p_success=0.0,
            reason_code=reason_code,
            explanation=detail,
            policy_version=self.version,
            constraints_applied=[reason_code],
            considered=considered or [],
            idempotency_key=idempotency_key(ctx.event.event_id, action, ctx.event.attempt_no),
        )
