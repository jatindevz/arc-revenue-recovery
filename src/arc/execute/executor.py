"""EXECUTE — carry out a decision, exactly once, and record it.

Responsibilities, in the order they matter:

1. **Never act twice on the same decision.** The idempotency key is checked
   against the ``actions`` table before anything else, and the table's unique
   index is the real guarantee. At-least-once webhook delivery plus a retrying
   worker means duplicate attempts are normal traffic, not an edge case, and a
   duplicate here means a customer is debited twice.
2. **Honour dry-run.** ``dry_run`` is the default. In dry-run every side effect is
   skipped but the full decision path still runs and is still audited, so an
   operator can inspect exactly what a live run would do.
3. **Audit everything, including refusals.** A suppressed action is written to the
   hash-chained log with its reason code. A log that only contains successes
   cannot answer "why did nothing happen to this customer".
4. **Distinguish transport failure from payment decline.** A 503 from the gateway
   is not "the customer did not pay". Conflating them corrupts the outcome data
   the scorer trains on.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from arc.domain import ActionResult, Decision, Diagnosis, FailureEvent
from arc.enums import ActionType, Channel
from arc.execute.gateway import GatewayResult, PaymentGateway
from arc.execute.outbox import RenderedMessage, SimulatedOutbox, TemplateError, choose_language, render
from arc.store import Store, utcnow
from arc.store.repo import action_exists, record_action, record_contact

logger = logging.getLogger("arc.execute")

GATEWAY_ACTIONS = {ActionType.AUTO_RETRY, ActionType.RETRY_AFTER_DOWNTIME}
CONTACT_ACTIONS = {
    ActionType.PRENOTIFY_THEN_DEBIT,
    ActionType.NUDGE_WITH_PAYMENT_LINK,
    ActionType.NUDGE_UPDATE_INSTRUMENT,
    ActionType.OFFER_ALT_METHOD,
}


class BatchCircuitBreaker:
    """Halt a batch whose own executions are mostly failing.

    Guards against a broken adapter or a bad credential burning the entire
    contact budget and the whole attempt allowance one event at a time. Only trips
    after a minimum sample so three unlucky failures at the start of a run do not
    stop it.
    """

    def __init__(self, threshold: float, *, min_samples: int = 20) -> None:
        self.threshold = threshold
        self.min_samples = min_samples
        self.attempts = 0
        self.errors = 0
        self.tripped = False
        self.trip_reason: str | None = None

    def record(self, *, transport_error: bool) -> None:
        self.attempts += 1
        if transport_error:
            self.errors += 1
        if self.attempts >= self.min_samples and not self.tripped:
            rate = self.errors / self.attempts
            if rate > self.threshold:
                self.tripped = True
                self.trip_reason = (
                    f"execution error rate {rate:.0%} over {self.attempts} attempts "
                    f"exceeds threshold {self.threshold:.0%}"
                )
                logger.error("circuit breaker tripped: %s", self.trip_reason)


@dataclass
class ExecutorDeps:
    store: Store
    gateway: PaymentGateway
    outbox: SimulatedOutbox
    templates: dict[str, Any]
    dry_run: bool
    breaker: BatchCircuitBreaker


class Executor:
    def __init__(self, deps: ExecutorDeps) -> None:
        self.deps = deps

    def execute(
        self,
        event: FailureEvent,
        diagnosis: Diagnosis,
        decision: Decision,
        *,
        now: datetime | None = None,
        sim_context: dict[str, Any] | None = None,
    ) -> ActionResult:
        now = now or utcnow()
        store = self.deps.store

        if decision.action in {ActionType.NO_ACTION, ActionType.HUMAN_REVIEW}:
            store.audit(
                "action_suppressed",
                {
                    "action": decision.action.value,
                    "reason_code": decision.reason_code,
                    "explanation": decision.explanation,
                    "arm": decision.arm.value,
                },
                event_id=event.event_id,
            )
            return ActionResult(
                event_id=event.event_id,
                idempotency_key=decision.idempotency_key,
                action=decision.action,
                channel=Channel.NONE,
                attempted_at=now,
                ok=True,
                dry_run=self.deps.dry_run,
                provider_ref=None,
                error=None,
                cost_paise=0,
            )

        if self.deps.breaker.tripped:
            return self._refused(event, decision, now, f"circuit_breaker: {self.deps.breaker.trip_reason}")

        if action_exists(store, decision.idempotency_key):
            logger.info("idempotent skip for %s", decision.idempotency_key)
            store.audit(
                "action_deduplicated",
                {"idempotency_key": decision.idempotency_key, "action": decision.action.value},
                event_id=event.event_id,
            )
            return ActionResult(
                event_id=event.event_id,
                idempotency_key=decision.idempotency_key,
                action=decision.action,
                channel=decision.channel,
                attempted_at=now,
                ok=True,
                dry_run=self.deps.dry_run,
                deduplicated=True,
            )

        if decision.action in GATEWAY_ACTIONS:
            result = self._do_gateway(event, diagnosis, decision, now, sim_context or {})
        elif decision.action in CONTACT_ACTIONS:
            result = self._do_contact(event, diagnosis, decision, now)
        else:
            result = self._refused(event, decision, now, f"unhandled action {decision.action.value}")

        recorded = record_action(store, result)
        if not recorded:
            # Lost a race with a concurrent worker. The other writer's action
            # stands; this one reports as deduplicated rather than retrying.
            return replace(result, deduplicated=True)

        store.audit(
            "action_executed",
            {
                "action": result.action.value,
                "channel": result.channel.value,
                "ok": result.ok,
                "dry_run": result.dry_run,
                "provider_ref": result.provider_ref,
                "error": result.error,
                "cost_paise": result.cost_paise,
                "idempotency_key": result.idempotency_key,
                "policy_version": decision.policy_version,
                "reason_code": decision.reason_code,
                "expected_value_paise": decision.expected_value_paise,
            },
            event_id=event.event_id,
        )
        return result

    # -- gateway path --------------------------------------------------------
    def _do_gateway(
        self,
        event: FailureEvent,
        diagnosis: Diagnosis,
        decision: Decision,
        now: datetime,
        sim_context: dict[str, Any],
    ) -> ActionResult:
        cost = decision.expected_cost_paise
        if self.deps.dry_run:
            return ActionResult(
                event_id=event.event_id,
                idempotency_key=decision.idempotency_key,
                action=decision.action,
                channel=Channel.GATEWAY,
                attempted_at=now,
                ok=True,
                dry_run=True,
                provider_ref="dry_run",
                cost_paise=0,
            )

        context = {
            "failure_class": diagnosis.failure_class.value,
            "error_code": event.error_code,
            "error_reason": event.error_reason,
            "attempt_no": event.attempt_no,
            **sim_context,
        }
        try:
            outcome: GatewayResult = self.deps.gateway.retry_payment(
                payment_id=event.payment_id,
                amount_paise=event.amount_paise,
                idempotency_key=decision.idempotency_key,
                context=context,
            )
        except Exception as exc:
            self.deps.breaker.record(transport_error=True)
            return ActionResult(
                event_id=event.event_id,
                idempotency_key=decision.idempotency_key,
                action=decision.action,
                channel=Channel.GATEWAY,
                attempted_at=now,
                ok=False,
                dry_run=False,
                error=f"gateway raised: {type(exc).__name__}: {exc}"[:300],
                cost_paise=cost,
            )

        # A transport-layer error is not a decline. Only the former counts toward
        # the circuit breaker, and only the latter is a real payment outcome.
        transport_error = outcome.error_code in {"SERVER_ERROR", "NETWORK"}
        self.deps.breaker.record(transport_error=transport_error)
        return ActionResult(
            event_id=event.event_id,
            idempotency_key=decision.idempotency_key,
            action=decision.action,
            channel=Channel.GATEWAY,
            attempted_at=now,
            ok=outcome.ok,
            dry_run=False,
            provider_ref=outcome.provider_ref,
            error=None if outcome.ok else f"{outcome.error_code}/{outcome.error_reason}: {outcome.detail}"[:300],
            cost_paise=cost,
        )

    # -- contact path --------------------------------------------------------
    def _do_contact(
        self, event: FailureEvent, diagnosis: Diagnosis, decision: Decision, now: datetime
    ) -> ActionResult:
        spec = (self.deps.templates.get("templates") or {}).get(decision.template_id or "")
        if not spec:
            return self._refused(
                event, decision, now, f"no template resolved for {decision.action.value}"
            )

        link = self.deps.gateway.create_payment_link(
            amount_paise=event.amount_paise,
            reference=f"arc_{event.event_id}",
            idempotency_key=f"{decision.idempotency_key}_link",
            context={},
        )
        variables = {
            "merchant_name": event.merchant_id[:20],
            "amount": f"{event.amount_paise / 100:.0f}",
            "link": link.provider_ref or "https://rzp.io/i/pending",
            "last4": event.card_last4 or "XXXX",
            "retry_date": decision.scheduled_for.strftime("%d %b"),
            "discount": "10",
        }
        allowed = set(spec.get("variables") or [])
        try:
            message = render(
                spec,
                {k: v for k, v in variables.items() if k in allowed},
                template_id=decision.template_id or "",
                language=choose_language(None),
                defaults=self.deps.templates.get("defaults") or {},
            )
        except TemplateError as exc:
            # A rendering violation blocks the send. Degrading to "send it anyway"
            # would put an unregistered message on the wire.
            self.deps.store.audit(
                "message_blocked",
                {"template_id": decision.template_id, "error": str(exc)},
                event_id=event.event_id,
            )
            return self._refused(event, decision, now, f"template violation: {exc}")

        if self.deps.dry_run:
            self.deps.store.audit(
                "message_dry_run",
                {**message.compliance_summary, "body": message.body},
                event_id=event.event_id,
            )
            return ActionResult(
                event_id=event.event_id,
                idempotency_key=decision.idempotency_key,
                action=decision.action,
                channel=message.channel,
                attempted_at=now,
                ok=True,
                dry_run=True,
                provider_ref="dry_run",
                cost_paise=0,
            )

        queued = self.deps.outbox.send(
            event_id=event.event_id,
            idempotency_key=decision.idempotency_key,
            message=message,
            contact_hash=event.customer.contact_hash,
            send_after=decision.scheduled_for,
            now=now,
        )
        if queued:
            record_contact(self.deps.store, event.customer.customer_id, message.channel, event.event_id)
        self.deps.breaker.record(transport_error=False)
        return ActionResult(
            event_id=event.event_id,
            idempotency_key=decision.idempotency_key,
            action=decision.action,
            channel=message.channel,
            attempted_at=now,
            ok=True,
            dry_run=False,
            provider_ref=f"outbox:{message.dlt_template_id}",
            cost_paise=decision.expected_cost_paise,
            deduplicated=not queued,
        )

    def _refused(
        self, event: FailureEvent, decision: Decision, now: datetime, reason: str
    ) -> ActionResult:
        self.deps.store.audit(
            "action_refused", {"action": decision.action.value, "reason": reason},
            event_id=event.event_id,
        )
        return ActionResult(
            event_id=event.event_id,
            idempotency_key=decision.idempotency_key,
            action=decision.action,
            channel=decision.channel,
            attempted_at=now,
            ok=False,
            dry_run=self.deps.dry_run,
            error=reason[:300],
            cost_paise=0,
        )
