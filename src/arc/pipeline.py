"""Pipeline orchestration — wires DETECT, DIAGNOSE, DECIDE, EXECUTE, MEASURE.

One function per stage boundary so each is separately testable, and one
``run_batch`` that composes them. The composition is deliberately linear and
synchronous: at this volume the bottleneck is the gateway, not CPU, and a
concurrent version would trade real debugging difficulty for throughput nobody
needs yet.
"""

from __future__ import annotations

import logging
import random
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any

from arc.config import Settings
from arc.decide import constraints as C
from arc.decide.policy import PolicyEngine
from arc.diagnose.llm_fallback import classify_with_llm
from arc.diagnose.scorer import RecoverabilityScorer
from arc.diagnose.taxonomy import TaxonomyMatcher, diagnose_deterministic
from arc.domain import Decision, Diagnosis, FailureEvent, RecoveryOutcome
from arc.enums import ActionType, Arm, Channel, FailureClass, Outcome
from arc.execute.executor import BatchCircuitBreaker, Executor, ExecutorDeps
from arc.execute.gateway import PaymentGateway
from arc.execute.outbox import SimulatedOutbox
from arc.llm.client import LLMClient
from arc.measure.evaluate import Observation
from arc.store import Store, utcnow
from arc.store.repo import (
    contacts_since,
    count_actions,
    save_decision,
    save_diagnosis,
    save_event,
    spend_today,
    upsert_outcome,
)

logger = logging.getLogger("arc.pipeline")


@dataclass
class Downtime:
    """An active issuer/PSP outage window."""

    instrument: str
    until: datetime

    def covers(self, event: FailureEvent) -> bool:
        return self.instrument in {event.bank, event.card_issuer, event.vpa_handle}


@dataclass
class RunContext:
    settings: Settings
    store: Store
    matcher: TaxonomyMatcher
    scorer: RecoverabilityScorer
    llm: LLMClient
    engine: PolicyEngine
    executor: Executor
    now: datetime
    downtimes: list[Downtime] = field(default_factory=list)
    profiles: dict[str, dict[str, Any]] = field(default_factory=dict)
    categories: dict[str, str] = field(default_factory=dict)
    rng: random.Random = field(default_factory=lambda: random.Random(20260903))

    def downtime_until(self, event: FailureEvent) -> datetime | None:
        for downtime in self.downtimes:
            if downtime.covers(event) and downtime.until > self.now:
                return downtime.until
        return None


def diagnose(ctx: RunContext, event: FailureEvent) -> Diagnosis:
    """Deterministic taxonomy first; LLM only on a total miss.

    The ordering is the AI-judgment argument in executable form. On a typical batch
    the rules resolve the large majority of events and the model is consulted for a
    small remainder, which the evaluation reports as an explicit source breakdown.
    """
    diagnosis = diagnose_deterministic(ctx.matcher, event)
    if diagnosis.failure_class is not FailureClass.UNKNOWN:
        return _attach_score(ctx, event, diagnosis)

    if not _has_error_signal(event):
        # Nothing to classify. Real exports contain rows where every error field
        # is blank, and asking a language model to infer a root cause from four
        # empty strings spends money to produce a guess. Straight to a human.
        return replace(
            diagnosis,
            source="no_error_signal",
            needs_human=True,
            rationale=(
                "the record carries no error code, reason, step or description; "
                "there is nothing to classify"
            ),
        )

    diagnosis = classify_with_llm(
        ctx.llm, event, taxonomy_version=ctx.matcher.version, store=ctx.store
    )
    return _attach_score(ctx, event, diagnosis)


def _has_error_signal(event: FailureEvent) -> bool:
    """True when there is any error text at all worth sending to a model."""
    return any(
        (value or "").strip()
        for value in (
            event.error_code,
            event.error_reason,
            event.error_step,
            event.error_source,
            event.error_description,
        )
    )


def _attach_score(ctx: RunContext, event: FailureEvent, diagnosis: Diagnosis) -> Diagnosis:
    """Record the model's no-intervention baseline probability on the diagnosis.

    Stored for observability rather than used directly by the policy engine, which
    re-queries per candidate action to obtain uplift. Having the baseline on record
    is what lets an operator ask "was this event ever likely to recover at all".
    """
    if not ctx.scorer.available or diagnosis.failure_class is FailureClass.UNKNOWN:
        return diagnosis
    baseline = ctx.scorer.predict_proba(event, diagnosis, ActionType.NO_ACTION)
    if baseline is None:
        return diagnosis
    return replace(
        diagnosis,
        recoverability_p=round(baseline, 4),
        scorer_version=ctx.scorer.version,
    )


def build_gate_context(ctx: RunContext, event: FailureEvent, diagnosis: Diagnosis) -> C.GateContext:
    """Assemble everything the compliance gates read.

    Counts come from the database rather than from in-memory state so that a
    restarted worker enforces the same caps a long-running one would. An attempt
    budget that resets on deploy is not a budget.
    """
    store = ctx.store
    stopping = ctx.settings.policy.get("stopping_rules", {})
    customer_id = event.customer.customer_id

    last_nudge_row = store.one(
        "SELECT MAX(sent_at) AS last FROM contact_ledger WHERE customer_id = ?", (customer_id,)
    )
    last_nudge_at = None
    if last_nudge_row and last_nudge_row["last"]:
        last_nudge_at = datetime.fromisoformat(last_nudge_row["last"])

    # Last gateway attempt on this event, for the NACH cooling period. Read from
    # the database rather than tracked in memory for the same reason as the caps:
    # a restarted worker must observe the same interval a long-running one would.
    last_gateway_row = store.one(
        "SELECT MAX(attempted_at) AS last FROM actions"
        " WHERE event_id = ? AND channel = 'gateway'",
        (event.event_id,),
    )
    last_gateway_attempt_at = None
    if last_gateway_row and last_gateway_row["last"]:
        last_gateway_attempt_at = datetime.fromisoformat(last_gateway_row["last"])

    ignored_row = store.one(
        "SELECT COUNT(*) AS n FROM contact_ledger cl"
        " LEFT JOIN outcomes o ON o.event_id = cl.event_id"
        " WHERE cl.customer_id = ? AND (o.outcome IS NULL OR o.outcome != 'recovered')",
        (customer_id,),
    )
    event_spend = store.one(
        "SELECT COALESCE(SUM(cost_paise), 0) AS s FROM actions WHERE event_id = ?",
        (event.event_id,),
    )

    return C.GateContext(
        event=event,
        diagnosis=diagnosis,
        now=ctx.now,
        policy=ctx.settings.policy,
        templates=ctx.settings.templates,
        gateway_attempts_used=count_actions(store, event.event_id, "gateway"),
        contact_attempts_used=count_actions(store, event.event_id, "contact"),
        contacts_24h=contacts_since(store, customer_id, 24, now=ctx.now),
        contacts_7d=contacts_since(store, customer_id, 24 * 7, now=ctx.now),
        consecutive_ignored=int(ignored_row["n"]) if ignored_row else 0,
        spend_today_paise=spend_today(store, now=ctx.now),
        spend_on_event_paise=int(event_spend["s"]) if event_spend else 0,
        last_nudge_at=last_nudge_at,
        last_gateway_attempt_at=last_gateway_attempt_at,
        active_downtime_until=ctx.downtime_until(event),
        kill_switch=ctx.settings.kill_switch,
        merchant_category=ctx.categories.get(event.event_id),
    )


def simulate_outcome(
    ctx: RunContext,
    event: FailureEvent,
    diagnosis: Diagnosis,
    decision: Decision,
    *,
    action_succeeded: bool | None,
) -> RecoveryOutcome:
    """Resolve whether the money came back, for the simulated environment.

    Runs only under the mock gateway. Against Razorpay test mode the outcome is
    whatever the API returned, and there is nothing to simulate.

    The important property: a control-arm event is resolved with
    ``ActionType.NO_ACTION``, so it receives the environment's organic recovery
    probability. That organic rate is the entire basis of the incremental claim —
    without it there is no way to separate "we recovered this" from "this recovered".
    """
    from arc.simulate.history import true_recovery_probability

    effective_action = decision.action if decision.arm is Arm.TREATMENT else ActionType.NO_ACTION
    if effective_action in {ActionType.HUMAN_REVIEW}:
        effective_action = ActionType.NO_ACTION

    probability = true_recovery_probability(
        diagnosis.failure_class,
        effective_action,
        customer=event.customer,
        amount_paise=event.amount_paise,
    )

    # A gateway retry that erred at the transport layer cannot have collected
    # money, regardless of what the environment's probability says.
    if action_succeeded is False and decision.channel is Channel.GATEWAY:
        probability = 0.0

    draw = ctx.rng.random()
    recovered = draw < probability
    cost_row = ctx.store.one(
        "SELECT COALESCE(SUM(cost_paise), 0) AS s FROM actions WHERE event_id = ?",
        (event.event_id,),
    )
    return RecoveryOutcome(
        event_id=event.event_id,
        arm=decision.arm,
        outcome=Outcome.RECOVERED if recovered else Outcome.NOT_RECOVERED,
        recovered_paise=event.amount_paise if recovered else 0,
        recovered_at=ctx.now + timedelta(hours=2) if recovered else None,
        intervention_cost_paise=int(cost_row["s"]) if cost_row else 0,
        attempts_used=count_actions(ctx.store, event.event_id, "gateway")
        + count_actions(ctx.store, event.event_id, "contact"),
    )


@dataclass
class BatchResult:
    run_id: str
    n_ingested: int
    n_duplicate: int
    observations: list[Observation]
    decisions: list[Decision]
    breaker_tripped: bool
    breaker_reason: str | None
    llm_usage: dict[str, int]
    gateway_mode: str
    dry_run: bool
    action_counts: dict[str, int] = field(default_factory=dict)
    reason_counts: dict[str, int] = field(default_factory=dict)
    simulated: bool = True


@dataclass
class ProcessResult:
    """Outcome of processing one webhook."""

    event: FailureEvent | None = None
    diagnosis: Diagnosis | None = None
    decision: Decision | None = None
    observation: Observation | None = None
    duplicate: bool = False
    error: str | None = None


def process_webhook(
    ctx: RunContext, webhook: dict[str, Any], *, simulate: bool = True
) -> ProcessResult:
    """Run one event through diagnose -> decide -> execute -> measure.

    Extracted so the HTTP webhook handler and the batch runner share one code
    path. A live webhook and a replayed batch must not be able to diverge in what
    they decide; if they could, the measured lift would not describe production.
    """
    from arc.detect.normalize import normalize

    store = ctx.store
    try:
        entity = (webhook.get("payload", {}).get("payment", {}) or {}).get("entity", {}) or {}
        event = normalize(
            webhook,
            merchant_id=webhook.get("account_id", "unknown"),
            profile=ctx.profiles.get(entity.get("customer_id")),
        )
        if category := webhook.get("arc_merchant_category"):
            ctx.categories[event.event_id] = category

        if not save_event(store, event):
            return ProcessResult(event=event, duplicate=True)

        diagnosis = diagnose(ctx, event)
        save_diagnosis(store, diagnosis)

        gate_ctx = build_gate_context(ctx, event, diagnosis)
        decision = ctx.engine.decide(gate_ctx)
        save_decision(store, decision)

        sim_context = {
            "near_payday": decision.scheduled_for.day
            in set(ctx.settings.policy.get("liquidity_retry", {}).get("prefer_days_of_month", [])),
            "prenotified": decision.action is ActionType.PRENOTIFY_THEN_DEBIT,
            "downtime_cleared": decision.action is ActionType.RETRY_AFTER_DOWNTIME,
        }
        result = ctx.executor.execute(
            event, diagnosis, decision, now=ctx.now, sim_context=sim_context
        )

        uplift_source = next(
            (
                entry.get("uplift_source", "prior")
                for entry in decision.considered
                if entry.get("action") == decision.action.value
            ),
            "prior" if not ctx.scorer.available else "model",
        )

        observation = None
        if simulate:
            outcome = simulate_outcome(
                ctx, event, diagnosis, decision,
                action_succeeded=None if result.dry_run else result.ok,
            )
            upsert_outcome(store, outcome)
            observation = Observation(
                event_id=event.event_id,
                arm=decision.arm,
                amount_paise=event.amount_paise,
                recovered=outcome.outcome is Outcome.RECOVERED,
                recovered_paise=outcome.recovered_paise,
                intervention_cost_paise=outcome.intervention_cost_paise,
                acted=decision.action not in {ActionType.NO_ACTION, ActionType.HUMAN_REVIEW},
                failure_class=diagnosis.failure_class.value,
                diagnosis_source=diagnosis.source,
                uplift_source=uplift_source,
                needs_human=diagnosis.needs_human
                or decision.action is ActionType.HUMAN_REVIEW,
            )
        return ProcessResult(
            event=event, diagnosis=diagnosis, decision=decision, observation=observation
        )
    except Exception as exc:
        logger.exception("event failed; skipping")
        store.audit(
            "event_error",
            {"error": f"{type(exc).__name__}: {exc}"[:400], "payload_keys": sorted(webhook)},
        )
        return ProcessResult(error=f"{type(exc).__name__}: {exc}"[:400])


def run_batch(
    ctx: RunContext,
    webhooks: list[dict[str, Any]],
    *,
    run_id: str,
    simulate: bool = True,
    on_progress: Any = None,
) -> BatchResult:
    """Process a batch end to end.

    A failure on one event is caught, audited and skipped. One malformed payload
    must not abort a run and lose the recoverable revenue in the rest of the batch.
    """
    store = ctx.store
    store.execute(
        "INSERT OR REPLACE INTO runs (run_id, started_at, policy_version, taxonomy_version,"
        " gateway_mode, dry_run, n_events) VALUES (?,?,?,?,?,?,?)",
        (
            run_id,
            ctx.now.isoformat(),
            ctx.settings.policy_version,
            ctx.settings.taxonomy_version,
            ctx.settings.gateway_mode(),
            int(ctx.settings.dry_run),
            len(webhooks),
        ),
    )

    observations: list[Observation] = []
    decisions: list[Decision] = []
    action_counts: dict[str, int] = {}
    reason_counts: dict[str, int] = {}
    n_ingested = n_duplicate = 0

    max_events = int(ctx.settings.policy.get("safety", {}).get("max_events_per_batch", 5000))
    if len(webhooks) > max_events:
        logger.warning("batch of %d exceeds cap %d; truncating", len(webhooks), max_events)
        webhooks = webhooks[:max_events]

    for index, webhook in enumerate(webhooks):
        outcome = process_webhook(ctx, webhook, simulate=simulate)
        if outcome.duplicate:
            n_duplicate += 1
        elif outcome.error is None and outcome.decision is not None:
            n_ingested += 1
            decision = outcome.decision
            decisions.append(decision)
            action_counts[decision.action.value] = action_counts.get(decision.action.value, 0) + 1
            reason_counts[decision.reason_code] = reason_counts.get(decision.reason_code, 0) + 1
            if outcome.observation is not None:
                observations.append(outcome.observation)
        if on_progress is not None and (index % 10 == 0 or index == len(webhooks) - 1):
            on_progress(index + 1, len(webhooks))

    store.execute(
        "UPDATE runs SET finished_at = ? WHERE run_id = ?", (utcnow().isoformat(), run_id)
    )
    return BatchResult(
        run_id=run_id,
        n_ingested=n_ingested,
        n_duplicate=n_duplicate,
        observations=observations,
        decisions=decisions,
        breaker_tripped=ctx.executor.deps.breaker.tripped,
        breaker_reason=ctx.executor.deps.breaker.trip_reason,
        llm_usage=ctx.llm.usage.as_dict(),
        gateway_mode=ctx.settings.gateway_mode(),
        dry_run=ctx.settings.dry_run,
        action_counts=action_counts,
        reason_counts=reason_counts,
        simulated=simulate,
    )


def build_run_context(
    settings: Settings,
    store: Store,
    *,
    gateway: PaymentGateway | None = None,
    llm: LLMClient | None = None,
    scorer: RecoverabilityScorer | None = None,
    now: datetime | None = None,
) -> RunContext:
    from pathlib import Path

    from arc.execute.gateway import build_gateway
    from arc.llm.client import SqliteCache

    if llm is None:
        llm = LLMClient(
            api_key=settings.llm.api_key,
            base_url=settings.llm.base_url,
            model=settings.llm.model,
            timeout=settings.llm.timeout_seconds,
            max_calls=settings.llm.max_calls_per_batch,
            cache=SqliteCache(store),
        )
    if scorer is None:
        scorer = RecoverabilityScorer.load(Path("models/recoverability.pkl"))
    if gateway is None:
        gateway = build_gateway(settings)

    breaker = BatchCircuitBreaker(
        float(settings.policy.get("stopping_rules", {}).get("halt_batch_if_failure_rate_above", 0.4))
    )
    executor = Executor(
        ExecutorDeps(
            store=store,
            gateway=gateway,
            outbox=SimulatedOutbox(store),
            templates=settings.templates,
            dry_run=settings.dry_run,
            breaker=breaker,
        )
    )
    return RunContext(
        settings=settings,
        store=store,
        matcher=TaxonomyMatcher(settings.taxonomy),
        scorer=scorer,
        llm=llm,
        engine=PolicyEngine(settings.policy, settings.templates, scorer,
                            rng=random.Random(settings.seed)),
        executor=executor,
        now=now or utcnow(),
        rng=random.Random(settings.seed + 17),
    )
