"""Read/write helpers for pipeline records.

Plain functions over a ``Store`` rather than an ORM. The queries are few and the
shapes are fixed; an ORM here would hide the exact SQL that the compliance caps
depend on.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from arc.domain import ActionResult, Decision, Diagnosis, FailureEvent, RecoveryOutcome
from arc.enums import Arm, Channel, Outcome
from arc.store import Store, iso, utcnow


def save_event(store: Store, event: FailureEvent) -> bool:
    """Insert an event. Returns False if already present (webhook replay)."""
    existing = store.one("SELECT 1 FROM events WHERE event_id = ?", (event.event_id,))
    if existing:
        return False
    with store.tx() as conn:
        conn.execute(
            "INSERT INTO events (event_id, merchant_id, loss_kind, occurred_at,"
            " amount_paise, currency, method, customer_id, error_reason, error_code,"
            " attempt_no, payload, ingested_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                event.event_id,
                event.merchant_id,
                event.loss_kind.value,
                event.occurred_at.isoformat(),
                event.amount_paise,
                event.currency,
                event.method.value,
                event.customer.customer_id,
                event.error_reason,
                event.error_code,
                event.attempt_no,
                json.dumps(event.to_json(), sort_keys=True),
                utcnow().isoformat(),
            ),
        )
    return True


def load_event(store: Store, event_id: str) -> dict[str, Any] | None:
    row = store.one("SELECT payload FROM events WHERE event_id = ?", (event_id,))
    return json.loads(row["payload"]) if row else None


def save_diagnosis(store: Store, d: Diagnosis) -> None:
    with store.tx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO diagnoses (event_id, failure_class, retryability,"
            " confidence, source, taxonomy_version, recoverability_p, scorer_version,"
            " needs_human, llm_tokens, rationale, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                d.event_id,
                d.failure_class.value,
                d.retryability.value,
                d.confidence,
                d.source,
                d.taxonomy_version,
                d.recoverability_p,
                d.scorer_version,
                int(d.needs_human),
                d.llm_tokens,
                d.rationale,
                utcnow().isoformat(),
            ),
        )


def save_decision(store: Store, decision: Decision) -> int:
    with store.tx() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS nxt FROM decisions WHERE event_id = ?",
            (decision.event_id,),
        ).fetchone()
        seq = int(row["nxt"])
        conn.execute(
            "INSERT INTO decisions (event_id, seq, arm, action, channel, scheduled_for,"
            " expected_value_paise, expected_cost_paise, p_success, reason_code,"
            " policy_version, idempotency_key, payload, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                decision.event_id,
                seq,
                decision.arm.value,
                decision.action.value,
                decision.channel.value,
                decision.scheduled_for.isoformat(),
                decision.expected_value_paise,
                decision.expected_cost_paise,
                decision.p_success,
                decision.reason_code,
                decision.policy_version,
                decision.idempotency_key,
                json.dumps(decision.to_json(), sort_keys=True),
                utcnow().isoformat(),
            ),
        )
    return seq


def record_action(store: Store, result: ActionResult) -> bool:
    """Persist an execution. Returns False when the idempotency key already
    exists, which is the duplicate-suppression path rather than an error."""
    try:
        with store.tx() as conn:
            conn.execute(
                "INSERT INTO actions (idempotency_key, event_id, action, channel,"
                " attempted_at, ok, dry_run, provider_ref, error, cost_paise)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    result.idempotency_key,
                    result.event_id,
                    result.action.value,
                    result.channel.value,
                    result.attempted_at.isoformat(),
                    int(result.ok),
                    int(result.dry_run),
                    result.provider_ref,
                    result.error,
                    result.cost_paise,
                ),
            )
        return True
    except Exception as exc:  # sqlite3.IntegrityError on the unique PK
        if "UNIQUE" in str(exc).upper():
            return False
        raise


def action_exists(store: Store, idempotency_key: str) -> bool:
    return store.one(
        "SELECT 1 FROM actions WHERE idempotency_key = ?", (idempotency_key,)
    ) is not None


def count_actions(store: Store, event_id: str, channel_group: str) -> int:
    """Count prior attempts for an event. ``channel_group`` is ``gateway`` or
    ``contact``; the two budgets are capped separately because a silent retry
    and an SMS have very different customer cost."""
    if channel_group == "gateway":
        sql = "SELECT COUNT(*) AS n FROM actions WHERE event_id = ? AND channel = 'gateway'"
    else:
        sql = (
            "SELECT COUNT(*) AS n FROM actions WHERE event_id = ?"
            " AND channel IN ('sms','whatsapp','email')"
        )
    row = store.one(sql, (event_id,))
    return int(row["n"]) if row else 0


def record_contact(store: Store, customer_id: str, channel: Channel, event_id: str) -> None:
    with store.tx() as conn:
        conn.execute(
            "INSERT INTO contact_ledger (customer_id, channel, sent_at, event_id)"
            " VALUES (?,?,?,?)",
            (customer_id, channel.value, utcnow().isoformat(), event_id),
        )


def contacts_since(store: Store, customer_id: str, hours: int, *, now: datetime | None = None) -> int:
    cutoff = (now or utcnow()) - timedelta(hours=hours)
    row = store.one(
        "SELECT COUNT(*) AS n FROM contact_ledger WHERE customer_id = ? AND sent_at >= ?",
        (customer_id, cutoff.isoformat()),
    )
    return int(row["n"]) if row else 0


def spend_today(store: Store, *, now: datetime | None = None) -> int:
    day_start = (now or utcnow()).replace(hour=0, minute=0, second=0, microsecond=0)
    row = store.one(
        "SELECT COALESCE(SUM(cost_paise), 0) AS s FROM actions WHERE attempted_at >= ?",
        (day_start.isoformat(),),
    )
    return int(row["s"]) if row else 0


def upsert_outcome(store: Store, outcome: RecoveryOutcome) -> None:
    with store.tx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO outcomes (event_id, arm, outcome, recovered_paise,"
            " recovered_at, intervention_cost_paise, attempts_used, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                outcome.event_id,
                outcome.arm.value,
                outcome.outcome.value,
                outcome.recovered_paise,
                iso(outcome.recovered_at),
                outcome.intervention_cost_paise,
                outcome.attempts_used,
                utcnow().isoformat(),
            ),
        )


def propose_taxonomy_entry(
    store: Store,
    signature: str,
    failure_class: str,
    retryability: str,
    confidence: float,
    rationale: str,
) -> None:
    """Record an LLM suggestion for human review. Upserts an occurrence counter
    so the review queue is ordered by how much money the gap is costing."""
    with store.tx() as conn:
        existing = conn.execute(
            "SELECT id, occurrences FROM taxonomy_proposals WHERE error_signature = ?",
            (signature,),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE taxonomy_proposals SET occurrences = ? WHERE id = ?",
                (int(existing["occurrences"]) + 1, existing["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO taxonomy_proposals (error_signature, proposed_class,"
                " proposed_retryability, confidence, rationale, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (signature, failure_class, retryability, confidence, rationale,
                 utcnow().isoformat()),
            )
