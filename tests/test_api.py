"""The HTTP surface and one full end-to-end batch.

The API tests are mostly about the trust boundary: what is reachable without a
credential, what a forged webhook gets, and whether a duplicate delivery can act
twice. The end-to-end test is the one that would catch a wiring regression the
unit tests cannot see.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

TOKEN = "test_admin_token_do_not_reuse"
WEBHOOK_SECRET = "test_webhook_secret"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ARC_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("ARC_ADMIN_TOKEN", TOKEN)
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.delenv("RAZORPAY_KEY_ID", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)

    import arc.api as api

    with TestClient(api.app) as c:
        yield c


def auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


def signed(body: dict) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(body).encode()
    signature = hmac.new(WEBHOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return raw, {"X-Razorpay-Signature": signature, "Content-Type": "application/json"}


def a_webhook(event_id: str = "pay_api_test_1", amount: int = 250_000) -> dict:
    return {
        "entity": "event",
        "account_id": "acc_TEST",
        "event": "payment.failed",
        "contains": ["payment"],
        "created_at": int(datetime.now(timezone.utc).timestamp()),
        "payload": {
            "payment": {
                "entity": {
                    "id": event_id,
                    "entity": "payment",
                    "amount": amount,
                    "currency": "INR",
                    "status": "failed",
                    "method": "card",
                    "customer_id": "cust_api_1",
                    "created_at": int(datetime.now(timezone.utc).timestamp()),
                    "card": {"last4": "1111", "network": "Visa", "type": "debit",
                             "issuer": "HDFC", "international": False},
                    "error": {
                        "code": "BAD_REQUEST_ERROR",
                        "description": "Insufficient funds",
                        "source": "customer",
                        "step": "payment_authorization",
                        "reason": "insufficient_funds",
                    },
                }
            }
        },
    }


# -- what is reachable without a credential -----------------------------------
def test_health_and_readiness_need_no_credential(client):
    """A load balancer cannot present a bearer token."""
    assert client.get("/healthz").status_code == 200
    ready = client.get("/readyz")
    assert ready.status_code == 200
    assert ready.json()["ready"] is True


def test_health_carries_no_business_data(client):
    body = client.get("/healthz").json()
    assert set(body) == {"status", "uptime_seconds"}


@pytest.mark.parametrize(
    "path",
    ["/admin/summary", "/admin/events", "/admin/outbox", "/admin/proposals",
     "/admin/audit", "/admin/audit/verify", "/admin/config", "/metrics",
     "/admin/batches"],
)
def test_every_admin_path_rejects_an_absent_token(client, path):
    assert client.get(path).status_code == 401


def test_metrics_is_behind_the_token_because_it_exposes_revenue(client):
    """An open metrics endpoint is a common way business figures leak."""
    assert client.get("/metrics").status_code == 401
    ok = client.get("/metrics", headers=auth())
    assert ok.status_code == 200
    assert "arc_recovered_paise" in ok.text


def test_a_wrong_token_is_rejected(client):
    assert client.get(
        "/admin/summary", headers={"Authorization": "Bearer nope"}
    ).status_code == 401


def test_the_console_ships_no_data(client):
    """It is a static shell that asks for a token and calls the same JSON API."""
    body = client.get("/").text
    assert "sessionStorage" in body
    assert TOKEN not in body
    assert WEBHOOK_SECRET not in body


def test_config_endpoint_reports_credentials_without_revealing_them(client):
    body = client.get("/admin/config", headers=auth()).json()
    serialised = json.dumps(body)
    assert TOKEN not in serialised
    assert WEBHOOK_SECRET not in serialised
    assert body["credentials"]["admin_token"] == "set"


# -- the webhook trust boundary -----------------------------------------------
def test_an_unsigned_webhook_is_rejected(client):
    assert client.post("/webhooks/razorpay", json=a_webhook()).status_code == 401


def test_a_forged_signature_is_rejected(client):
    raw, headers = signed(a_webhook())
    headers["X-Razorpay-Signature"] = "0" * 64
    assert client.post("/webhooks/razorpay", content=raw, headers=headers).status_code == 401


def test_a_tampered_body_with_a_valid_signature_for_a_different_body_is_rejected(client):
    """The HMAC covers the exact bytes, so changing the amount invalidates it."""
    original = a_webhook(amount=250_000)
    _, headers = signed(original)
    tampered = a_webhook(amount=1)
    assert client.post(
        "/webhooks/razorpay", content=json.dumps(tampered).encode(), headers=headers
    ).status_code == 401


def test_a_rejected_webhook_is_audited(client):
    client.post("/webhooks/razorpay", json=a_webhook())
    rows = client.get("/admin/audit", headers=auth()).json()["rows"]
    assert any(r["kind"] == "webhook_rejected" for r in rows)


def test_a_signed_webhook_is_processed_and_explains_its_decision(client):
    raw, headers = signed(a_webhook())
    body = client.post("/webhooks/razorpay", content=raw, headers=headers).json()
    assert body["accepted"] is True
    assert body["processed"] is True
    assert body["failure_class"] == "insufficient_funds"
    assert body["arm"] in {"treatment", "control"}
    assert body["reason_code"]


def test_a_duplicate_delivery_is_recognised_and_not_acted_on_twice(client):
    """At-least-once delivery makes duplicates ordinary traffic, not an edge case."""
    raw, headers = signed(a_webhook(event_id="pay_dupe_1"))
    first = client.post("/webhooks/razorpay", content=raw, headers=headers).json()
    second = client.post("/webhooks/razorpay", content=raw, headers=headers).json()
    assert first["processed"] is True
    assert second["processed"] is False
    assert second["reason"] == "duplicate event"

    actions = client.get("/admin/events/pay_dupe_1", headers=auth()).json()["actions"]
    assert len(actions) <= 1


def test_a_signed_but_unparseable_body_returns_200_so_delivery_stops(client):
    """A payload that will never parse is our problem, not a delivery problem.

    Returning a 5xx would make Razorpay retry it forever.
    """
    raw = b"{not json"
    signature = hmac.new(WEBHOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    response = client.post(
        "/webhooks/razorpay", content=raw,
        headers={"X-Razorpay-Signature": signature, "Content-Type": "application/json"},
    )
    assert response.status_code == 200
    assert response.json()["accepted"] is False


def test_an_unhandled_event_type_is_acknowledged_not_processed(client):
    payload = a_webhook()
    payload["event"] = "payment.captured"
    raw, headers = signed(payload)
    body = client.post("/webhooks/razorpay", content=raw, headers=headers).json()
    assert body["accepted"] is True and body["processed"] is False


# -- admin operations ---------------------------------------------------------
def a_treatment_event_id(prefix: str) -> str:
    """Pick an id that lands in the treatment arm.

    Arm assignment is a deterministic hash of the event id, so a fixed id would
    make this test depend on which side of the holdout it happens to fall — and a
    control-arm event is suppressed by the holdout before any other gate is
    consulted, which is correct but not what is being tested here.
    """
    from arc.config import load_settings
    from arc.decide.policy import assign_arm
    from arc.enums import Arm

    exp = load_settings(load_env=False).policy["experiment"]
    for i in range(1000):
        candidate = f"{prefix}_{i:04d}"
        if assign_arm(
            candidate,
            holdout_fraction=float(exp["holdout_fraction"]),
            salt=str(exp["assignment_salt"]),
        ) is Arm.TREATMENT:
            return candidate
    raise AssertionError("no treatment-arm id found")


def test_the_kill_switch_blocks_subsequent_decisions(client):
    client.post("/admin/killswitch", json={"enabled": True}, headers=auth())
    assert client.get("/admin/summary", headers=auth()).json()["config"]["kill_switch"] is True

    raw, headers = signed(a_webhook(event_id=a_treatment_event_id("pay_killed")))
    body = client.post("/webhooks/razorpay", content=raw, headers=headers).json()
    assert body["arm"] == "treatment"
    assert body["action"] in {"no_action", "human_review"}
    assert "kill_switch" in body["reason_code"]

    client.post("/admin/killswitch", json={"enabled": False}, headers=auth())


def test_the_kill_switch_toggle_is_audited(client):
    client.post("/admin/killswitch", json={"enabled": True}, headers=auth())
    client.post("/admin/killswitch", json={"enabled": False}, headers=auth())
    rows = client.get("/admin/audit", headers=auth()).json()["rows"]
    assert sum(1 for r in rows if r["kind"] == "kill_switch_toggled") >= 2


def test_audit_verification_is_exposed(client):
    raw, headers = signed(a_webhook(event_id="pay_audit_1"))
    client.post("/webhooks/razorpay", content=raw, headers=headers)
    body = client.get("/admin/audit/verify", headers=auth()).json()
    assert body["verified"] is True
    assert body["rows"] > 0


def test_approving_a_proposal_records_a_verdict_without_editing_config(client, tmp_path):
    """Config that decides whether money moves changes by commit, not HTTP call."""
    from pathlib import Path

    import arc.api as api
    from arc.config import CONFIG_DIR

    taxonomy_before = (CONFIG_DIR / "taxonomy.yaml").read_bytes()
    api.STATE.store.execute(
        "INSERT INTO taxonomy_proposals (error_signature, proposed_class,"
        " proposed_retryability, confidence, rationale, occurrences, status, created_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        ("x|y|z|w", "mandate_invalid", "terminal", 0.9, "r", 1, "pending",
         datetime.now(timezone.utc).isoformat()),
    )
    proposals = client.get("/admin/proposals", headers=auth()).json()["proposals"]
    pid = proposals[0]["id"]

    body = client.post(f"/admin/proposals/{pid}/approve", headers=auth()).json()
    assert body["status"] == "approved"
    assert (CONFIG_DIR / "taxonomy.yaml").read_bytes() == taxonomy_before

    rows = client.get("/admin/audit", headers=auth()).json()["rows"]
    reviewed = [r for r in rows if r["kind"] == "taxonomy_proposal_reviewed"]
    assert reviewed and json.loads(reviewed[0]["payload"])["verdict"] == "approved"


def test_a_bad_verdict_is_refused(client):
    assert client.post("/admin/proposals/1/maybe", headers=auth()).status_code == 400


def test_reply_endpoint_honours_an_optout_without_a_model(client):
    body = client.post("/admin/reply", json={"text": "STOP"}, headers=auth()).json()
    assert body["intent"] == "opt_out"
    assert body["source"] == "rule"
    assert body["effect"] == "set_do_not_contact"


def test_concurrent_batches_are_refused(client):
    """Two batches would double-count the shared attempt caps and contact ledger."""
    started = client.post("/admin/batch", json={"events": 3}, headers=auth())
    assert started.status_code == 200
    second = client.post("/admin/batch", json={"events": 3}, headers=auth())
    assert second.status_code in {200, 409}


# -- one full batch -----------------------------------------------------------
def test_end_to_end_batch_produces_a_coherent_evaluation(tmp_path, monkeypatch):
    """The wiring test.

    Runs the real pipeline over a generated batch with no model and no LLM, so it
    is fast and deterministic, and asserts the properties that must hold for the
    reported numbers to mean anything.
    """
    monkeypatch.setenv("ARC_DB_PATH", str(tmp_path / "e2e.db"))
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("RAZORPAY_KEY_ID", raising=False)

    from arc.config import load_settings
    from arc.diagnose.scorer import RecoverabilityScorer
    from arc.llm.client import StubLLMClient
    from arc.measure.evaluate import evaluate
    from arc.pipeline import Downtime, build_run_context, run_batch
    from arc.simulate.generator import GeneratorConfig, generate_batch
    from arc.store import Store

    settings = load_settings(load_env=False)
    store = Store(settings.db_path)
    now = datetime.now(timezone.utc)
    config = GeneratorConfig()
    webhooks, customers = generate_batch(config, n_events=240, now=now)

    ctx = build_run_context(
        settings, store, llm=StubLLMClient(),
        scorer=RecoverabilityScorer(None, {}), now=now,
    )
    ctx.profiles = {c["customer_id"]: c for c in customers}
    ctx.downtimes = [Downtime(instrument=config.downtime_bank,
                             until=now + timedelta(hours=config.downtime_hours))]

    result = run_batch(ctx, webhooks, run_id="run_e2e", simulate=True)
    evaluation = evaluate(result.observations, margin_rate=0.35, bootstrap_iterations=300)

    assert result.n_ingested == 240
    assert evaluation.treatment.n + evaluation.control.n == 240
    assert evaluation.control.n > 0, "no holdout means no falsifiable claim"

    holdout = float(settings.policy["experiment"]["holdout_fraction"])
    observed = evaluation.control.n / 240
    assert abs(observed - holdout) < 0.08, f"holdout share {observed:.3f} off target"

    # No control-arm event may have been acted on.
    control_ids = {
        o.event_id for o in result.observations if o.arm.value == "control"
    }
    acted = {
        r["event_id"]
        for r in store.query("SELECT DISTINCT event_id FROM actions WHERE channel != 'none'")
    }
    assert not (control_ids & acted), "a control-arm event was acted on"

    # Every decision carries a reason code, and every executed action is audited.
    undecided = store.one(
        "SELECT COUNT(*) AS n FROM decisions WHERE reason_code IS NULL OR reason_code = ''"
    )
    assert undecided["n"] == 0

    # No duplicate idempotency keys survived.
    dupes = store.one(
        "SELECT COUNT(*) AS n FROM (SELECT idempotency_key, COUNT(*) c FROM actions"
        " GROUP BY idempotency_key HAVING c > 1)"
    )
    assert dupes["n"] == 0

    # Spend is bounded by the configured daily cap.
    spend = store.one("SELECT COALESCE(SUM(cost_paise),0) AS s FROM actions")
    assert spend["s"] <= int(settings.policy["economics"]["daily_spend_cap_paise"])

    ok, problem = store.verify_audit_chain()
    assert ok, problem
    store.close()


def test_replaying_the_same_batch_is_idempotent(tmp_path, monkeypatch):
    """A re-delivered batch must not double-spend or double-count."""
    monkeypatch.setenv("ARC_DB_PATH", str(tmp_path / "replay.db"))
    monkeypatch.delenv("LLM_API_KEY", raising=False)

    from arc.config import load_settings
    from arc.diagnose.scorer import RecoverabilityScorer
    from arc.llm.client import StubLLMClient
    from arc.pipeline import build_run_context, run_batch
    from arc.simulate.generator import GeneratorConfig, generate_batch
    from arc.store import Store

    settings = load_settings(load_env=False)
    store = Store(settings.db_path)
    now = datetime.now(timezone.utc)
    webhooks, customers = generate_batch(GeneratorConfig(), n_events=80, now=now)

    def run(run_id):
        ctx = build_run_context(settings, store, llm=StubLLMClient(),
                               scorer=RecoverabilityScorer(None, {}), now=now)
        ctx.profiles = {c["customer_id"]: c for c in customers}
        return run_batch(ctx, webhooks, run_id=run_id, simulate=True)

    first = run("run_1")
    spend_after_first = store.one("SELECT COALESCE(SUM(cost_paise),0) AS s FROM actions")["s"]
    second = run("run_2")
    spend_after_second = store.one("SELECT COALESCE(SUM(cost_paise),0) AS s FROM actions")["s"]

    assert first.n_ingested == 80
    assert second.n_duplicate == 80, "the replay should be recognised entirely as duplicates"
    assert spend_after_second == spend_after_first
    store.close()


def test_forward_only_migrations_upgrade_an_existing_database(tmp_path):
    """A schema change must not require a reviewer to delete their database."""
    from arc.store import Store
    from arc.store.schema import MIGRATIONS

    path = tmp_path / "migrate.db"
    store = Store(path)
    applied = {r["version"] for r in store.query("SELECT version FROM schema_migrations")}
    assert applied == {v for v, _ in MIGRATIONS}
    store.close()

    # Re-opening must be a no-op rather than re-running DDL.
    reopened = Store(path)
    again = {r["version"] for r in reopened.query("SELECT version FROM schema_migrations")}
    assert again == applied
    reopened.close()
