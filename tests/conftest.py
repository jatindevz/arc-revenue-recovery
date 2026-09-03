"""Shared fixtures.

Every test builds its own in-memory-ish store in a temp directory rather than
sharing one. Tests that share a database share attempt caps and contact ledgers,
which makes gate tests pass or fail depending on execution order.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from arc.config import load_settings
from arc.domain import Customer, Diagnosis, FailureEvent
from arc.enums import FailureClass, LossKind, Method, Retryability
from arc.store import Store

IST = timezone(timedelta(hours=5, minutes=30))


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("ARC_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.delenv("RAZORPAY_KEY_ID", raising=False)
    monkeypatch.delenv("RAZORPAY_KEY_SECRET", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    return load_settings(load_env=False)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store.db")
    yield s
    s.close()


@pytest.fixture
def customer():
    return Customer(
        customer_id="cust_test_001",
        contact_hash="a" * 32,
        email_hash="b" * 32,
        has_sms_consent=True,
        has_whatsapp_consent=True,
        has_promo_consent=False,
        do_not_contact=False,
        prior_failures_90d=1,
        prior_recoveries_90d=1,
        tenure_days=400,
        lifetime_value_paise=500_000,
    )


@pytest.fixture
def make_event(customer):
    def _make(
        *,
        amount_paise: int = 250_000,
        method: Method = Method.CARD,
        loss_kind: LossKind = LossKind.PAYMENT_FAILED,
        error_reason: str = "insufficient_funds",
        error_code: str = "BAD_REQUEST_ERROR",
        occurred_at: datetime | None = None,
        attempt_no: int = 1,
        cust: Customer | None = None,
        event_id: str = "pay_test_0001",
    ) -> FailureEvent:
        return FailureEvent(
            event_id=event_id,
            payment_id=event_id,
            merchant_id="acc_TEST",
            customer=cust or customer,
            amount_paise=amount_paise,
            currency="INR",
            method=method,
            loss_kind=loss_kind,
            occurred_at=occurred_at or datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc),
            attempt_no=attempt_no,
            error_code=error_code,
            error_description="test failure",
            error_source="customer",
            error_step="payment_authorization",
            error_reason=error_reason,
        )

    return _make


@pytest.fixture
def diagnosis():
    def _make(
        failure_class: FailureClass = FailureClass.INSUFFICIENT_FUNDS,
        retryability: Retryability = Retryability.RETRY_AFTER_WINDOW,
        *,
        needs_human: bool = False,
        event_id: str = "pay_test_0001",
    ) -> Diagnosis:
        return Diagnosis(
            event_id=event_id,
            failure_class=failure_class,
            retryability=retryability,
            confidence=0.95,
            source="reason_exact",
            taxonomy_version="test",
            rationale="fixture",
            needs_human=needs_human,
        )

    return _make
