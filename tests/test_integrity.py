"""Idempotency, the audit chain, and the webhook trust boundary.

These three are grouped because they are the properties that make the system
trustworthy rather than merely functional: an action happens once, the record of
it cannot be quietly altered, and nothing enters the pipeline unauthenticated.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from arc.decide.policy import assign_arm, idempotency_key
from arc.detect.webhook import (
    WebhookAuthError,
    compute_signature,
    verify_bearer,
    verify_signature,
)
from arc.domain import ActionResult
from arc.enums import ActionType, Arm, Channel
from arc.store.repo import action_exists, record_action

NOW = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)


# -- idempotency --------------------------------------------------------------
def test_idempotency_key_is_derived_not_random():
    """A UUID would make every retry look like a new action.

    Deriving the key from (event, action, attempt) is what lets the database
    recognise a duplicate at all.
    """
    a = idempotency_key("pay_1", ActionType.AUTO_RETRY, 1)
    b = idempotency_key("pay_1", ActionType.AUTO_RETRY, 1)
    assert a == b


def test_idempotency_key_separates_attempts_and_actions():
    base = idempotency_key("pay_1", ActionType.AUTO_RETRY, 1)
    assert base != idempotency_key("pay_1", ActionType.AUTO_RETRY, 2)
    assert base != idempotency_key("pay_1", ActionType.NUDGE_WITH_PAYMENT_LINK, 1)
    assert base != idempotency_key("pay_2", ActionType.AUTO_RETRY, 1)


def test_the_database_is_the_idempotency_guarantee(store, make_event):
    """Not the in-process check. A second worker has its own memory.

    At-least-once webhook delivery plus a retrying worker means duplicate attempts
    are ordinary traffic, and a duplicate here debits a customer twice.
    """
    from arc.store.repo import save_event

    event = make_event(event_id="pay_1")
    save_event(store, event)
    result = ActionResult(
        event_id="pay_1",
        idempotency_key=idempotency_key("pay_1", ActionType.AUTO_RETRY, 1),
        action=ActionType.AUTO_RETRY,
        channel=Channel.GATEWAY,
        attempted_at=NOW,
        ok=True,
        dry_run=False,
        cost_paise=50,
    )
    assert record_action(store, result) is True
    assert action_exists(store, result.idempotency_key) is True
    assert record_action(store, result) is False, "second write must be refused"

    rows = store.query("SELECT COUNT(*) AS n FROM actions WHERE event_id = 'pay_1'")
    assert rows[0]["n"] == 1


def test_an_action_cannot_reference_an_event_that_does_not_exist(store):
    """The foreign key is deliberate: an orphan action is an unexplainable charge."""
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        record_action(
            store,
            ActionResult(
                event_id="pay_does_not_exist",
                idempotency_key="arc_orphan",
                action=ActionType.AUTO_RETRY,
                channel=Channel.GATEWAY,
                attempted_at=NOW,
                ok=True,
                dry_run=False,
            ),
        )


def test_spend_is_counted_once_after_a_duplicate_attempt(store, make_event):
    from arc.store.repo import save_event

    save_event(store, make_event(event_id="pay_1"))
    result = ActionResult(
        event_id="pay_1",
        idempotency_key=idempotency_key("pay_1", ActionType.NUDGE_WITH_PAYMENT_LINK, 1),
        action=ActionType.NUDGE_WITH_PAYMENT_LINK,
        channel=Channel.SMS,
        attempted_at=NOW,
        ok=True,
        dry_run=False,
        cost_paise=25,
    )
    record_action(store, result)
    record_action(store, result)
    total = store.one("SELECT COALESCE(SUM(cost_paise),0) AS s FROM actions")
    assert total["s"] == 25


# -- arm assignment -----------------------------------------------------------
def test_arm_assignment_is_deterministic_for_an_event():
    """Reproducibility is the point: a replay must land in the same arm.

    If arm assignment were random per run, the same event could be treated on one
    run and held out on the next, and the measured lift would not be replayable.
    """
    first = assign_arm("pay_abc", holdout_fraction=0.2, salt="s")
    for _ in range(20):
        assert assign_arm("pay_abc", holdout_fraction=0.2, salt="s") is first


def test_holdout_fraction_is_approximately_honoured():
    ids = [f"pay_{i:06d}" for i in range(8000)]
    control = sum(
        1 for i in ids if assign_arm(i, holdout_fraction=0.2, salt="arc") is Arm.CONTROL
    )
    share = control / len(ids)
    assert 0.18 < share < 0.22, f"holdout share {share:.3f} is off target"


def test_salt_changes_the_split_so_experiments_do_not_reuse_the_same_customers():
    a = {i for i in range(3000) if assign_arm(f"pay_{i}", holdout_fraction=0.2, salt="exp_a") is Arm.CONTROL}
    b = {i for i in range(3000) if assign_arm(f"pay_{i}", holdout_fraction=0.2, salt="exp_b") is Arm.CONTROL}
    assert a != b


def test_zero_holdout_puts_everything_in_treatment():
    assert all(
        assign_arm(f"pay_{i}", holdout_fraction=0.0, salt="s") is Arm.TREATMENT
        for i in range(200)
    )


# -- audit chain --------------------------------------------------------------
def test_audit_chain_verifies_on_a_clean_log(store):
    for i in range(25):
        store.audit("test_event", {"i": i})
    ok, problem = store.verify_audit_chain()
    assert ok and problem is None


def test_altering_a_payload_breaks_the_chain(store):
    """Tamper-evidence is the property being claimed, so it is tested by tampering."""
    for i in range(10):
        store.audit("decision", {"amount_paise": 1000 + i})
    assert store.verify_audit_chain()[0]

    store.execute(
        "UPDATE audit_log SET payload = ? WHERE seq = 5",
        (json.dumps({"amount_paise": 999999}),),
    )
    ok, problem = store.verify_audit_chain()
    assert not ok
    assert "seq=5" in problem and "row_hash mismatch" in problem


def test_deleting_a_row_breaks_the_chain(store):
    for i in range(10):
        store.audit("decision", {"i": i})
    store.execute("DELETE FROM audit_log WHERE seq = 4")
    ok, problem = store.verify_audit_chain()
    assert not ok


def test_first_row_chains_from_the_genesis_hash(store):
    from arc.store.schema import GENESIS_HASH

    store.audit("first", {})
    row = store.one("SELECT prev_hash FROM audit_log ORDER BY seq LIMIT 1")
    assert row["prev_hash"] == GENESIS_HASH


def test_suppressions_are_audited_not_only_successes(store):
    """A log containing only successes cannot answer "why did nothing happen"."""
    store.audit("action_suppressed", {"reason_code": "blocked_dnc"}, event_id="pay_1")
    rows = store.query("SELECT kind FROM audit_log WHERE event_id = 'pay_1'")
    assert [r["kind"] for r in rows] == ["action_suppressed"]


# -- webhook authentication ---------------------------------------------------
def test_signature_is_verified_over_the_exact_raw_bytes():
    """Re-serialising JSON changes whitespace and key order and breaks the digest.

    The usual "fix" for that is to disable verification, so the API layer hands
    the raw body straight to this check before anything parses it.
    """
    secret = "whsec_test"
    raw = b'{"event":"payment.failed","payload":{"a":1}}'
    verify_signature(raw, compute_signature(raw, secret), secret)

    reserialised = json.dumps(json.loads(raw), separators=(", ", ": ")).encode()
    assert reserialised != raw
    with pytest.raises(WebhookAuthError):
        verify_signature(reserialised, compute_signature(raw, secret), secret)


def test_absent_secret_rejects_instead_of_accepting_everything():
    """"No secret configured, so accept everything" is an unauthenticated write
    path into a money pipeline, and it is the kind of default that survives to
    production unnoticed."""
    with pytest.raises(WebhookAuthError) as exc:
        verify_signature(b"{}", "anything", None)
    assert "not configured" in str(exc.value)


def test_missing_and_wrong_signatures_are_both_rejected():
    secret = "whsec_test"
    with pytest.raises(WebhookAuthError):
        verify_signature(b"{}", None, secret)
    with pytest.raises(WebhookAuthError):
        verify_signature(b"{}", "0" * 64, secret)


def test_bearer_check_is_closed_by_default():
    """An unset admin token must lock the surface, not open it."""
    assert verify_bearer("Bearer x", None) is False
    assert verify_bearer(None, "expected") is False
    assert verify_bearer("Bearer expected", "expected") is True
    assert verify_bearer("expected", "expected") is True
    assert verify_bearer("Bearer wrong", "expected") is False
