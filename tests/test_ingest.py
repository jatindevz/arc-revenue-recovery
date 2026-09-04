"""Ingesting a real merchant export.

The properties worth protecting here are about *refusal*, not parsing. A payments
export is the first place real customer data would enter the system, so the tests
that matter are: identifiers do not survive the boundary, a row with no error
detail is not given a guessed diagnosis, and a malformed file fails by row number
instead of silently importing a fraction of itself.
"""

from __future__ import annotations

import csv
import json

import pytest

from arc.detect.ingest import IngestError, IngestReport, read, row_to_payment_entity
from arc.detect.normalize import hash_contact, normalize

HEADER = [
    "id", "amount", "currency", "status", "method", "created_at", "customer_id",
    "contact", "email", "error_code", "error_description", "error_source",
    "error_step", "error_reason", "card_last4", "card_network", "card_issuer",
]


def write_csv(path, rows, header=None):
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=header or HEADER)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return path


def a_row(**overrides):
    row = {
        "id": "pay_real_0001",
        "amount": "250000",
        "currency": "INR",
        "status": "failed",
        "method": "card",
        "created_at": "1788400000",
        "customer_id": "cust_real_1",
        "contact": "+919812345678",
        "email": "someone@example.com",
        "error_code": "BAD_REQUEST_ERROR",
        "error_description": "Insufficient funds",
        "error_source": "customer",
        "error_step": "payment_authorization",
        "error_reason": "insufficient_funds",
        "card_last4": "4242",
        "card_network": "Visa",
        "card_issuer": "HDFC",
    }
    row.update(overrides)
    return row


# -- the boundary must not leak identifiers -----------------------------------
def test_the_email_column_never_reaches_the_payload(tmp_path):
    """Nothing downstream reads an email, and a field nobody reads is a field
    nobody notices leaking."""
    path = write_csv(tmp_path / "export.csv", [a_row()])
    rows, _ = read(path)
    assert "email" not in rows[0]
    assert "someone@example.com" not in json.dumps(rows[0])


def test_the_phone_number_is_stored_only_as_a_digest(tmp_path):
    path = write_csv(tmp_path / "export.csv", [a_row(contact="+919812345678")])
    rows, _ = read(path)
    event = normalize(rows[0])
    assert event.customer.contact_hash == hash_contact("+919812345678")
    assert "919812345678" not in event.customer.contact_hash


def test_email_is_stripped_from_jsonl_webhook_bodies_too(tmp_path):
    body = {
        "entity": "event",
        "event": "payment.failed",
        "created_at": 1788400000,
        "email": "envelope@example.com",
        "payload": {"payment": {"entity": {
            "id": "pay_j1", "amount": 100000, "currency": "INR", "method": "upi",
            "created_at": 1788400000, "email": "entity@example.com",
            "error": {"reason": "insufficient_funds"},
        }}},
    }
    path = tmp_path / "hooks.jsonl"
    path.write_text(json.dumps(body) + "\n", encoding="utf-8")
    rows, _ = read(path)
    assert "envelope@example.com" not in json.dumps(rows[0])
    assert "entity@example.com" not in json.dumps(rows[0])


# -- nothing is invented -------------------------------------------------------
def test_a_row_with_no_error_detail_keeps_no_error_detail(tmp_path):
    """The tempting bug is defaulting a blank reason to something plausible.
    That manufactures a diagnosis out of missing data."""
    blank = a_row(error_code="", error_description="", error_source="",
                  error_step="", error_reason="")
    path = write_csv(tmp_path / "export.csv", [blank])
    rows, report = read(path)
    assert "error" not in rows[0]
    assert report.missing_error_reason == 1

    event = normalize(rows[0])
    assert event.error_reason is None
    assert event.error_code is None


def test_missing_error_reasons_are_counted_so_a_thin_export_is_visible(tmp_path):
    rows = [a_row(id=f"pay_{i}", error_reason="" if i % 2 else "insufficient_funds")
            for i in range(10)]
    path = write_csv(tmp_path / "export.csv", rows)
    _, report = read(path)
    assert report.missing_error_reason == 5
    assert report.events == 10


def test_successful_payments_are_skipped_and_counted(tmp_path):
    rows = [a_row(id="pay_ok", status="captured"), a_row(id="pay_bad", status="failed")]
    path = write_csv(tmp_path / "export.csv", rows)
    payloads, report = read(path)
    assert len(payloads) == 1
    assert payloads[0]["id"] == "pay_bad"
    assert report.skipped_non_failures == 1


# -- malformed input fails loudly ---------------------------------------------
def test_a_row_without_a_payment_id_names_the_row_number(tmp_path):
    path = write_csv(tmp_path / "export.csv", [a_row(), a_row(id="")])
    with pytest.raises(IngestError, match="row 3"):
        read(path)


def test_a_non_numeric_amount_is_refused_not_coerced_to_zero(tmp_path):
    path = write_csv(tmp_path / "export.csv", [a_row(amount="not a number")])
    with pytest.raises(IngestError, match="amount"):
        read(path)


def test_an_unsupported_extension_is_refused_rather_than_sniffed(tmp_path):
    path = tmp_path / "export.xlsx"
    path.write_bytes(b"not really a spreadsheet")
    with pytest.raises(IngestError, match="unsupported extension"):
        read(path)


def test_a_missing_file_says_so(tmp_path):
    with pytest.raises(IngestError, match="does not exist"):
        read(tmp_path / "nope.csv")


def test_an_export_of_only_successes_is_an_error_not_an_empty_success(tmp_path):
    """Silently reporting "0 events, all good" would hide a wrong export."""
    path = write_csv(tmp_path / "export.csv", [a_row(status="captured")])
    with pytest.raises(IngestError, match="no failure events"):
        read(path)


def test_invalid_json_names_the_line(tmp_path):
    path = tmp_path / "hooks.jsonl"
    path.write_text('{"ok": true}\nnot json at all\n', encoding="utf-8")
    with pytest.raises(IngestError, match="line 2"):
        read(path)


# -- column tolerance ----------------------------------------------------------
def test_common_column_aliases_are_accepted(tmp_path):
    """People re-export through spreadsheets and the headers drift."""
    header = ["payment_id", "amount_paise", "reason", "payment_method", "phone", "status"]
    rows = [{
        "payment_id": "pay_alias_1", "amount_paise": "150000",
        "reason": "card_expired", "payment_method": "card",
        "phone": "+919800000000", "status": "failed",
    }]
    path = write_csv(tmp_path / "export.csv", rows, header=header)
    payloads, _ = read(path)
    assert payloads[0]["id"] == "pay_alias_1"
    assert payloads[0]["amount"] == 150_000
    assert payloads[0]["error"]["reason"] == "card_expired"


def test_a_rupee_formatted_amount_is_read_as_an_integer(tmp_path):
    path = write_csv(tmp_path / "export.csv", [a_row(amount="2,50,000")])
    payloads, _ = read(path)
    assert payloads[0]["amount"] == 250_000


def test_a_csv_with_no_header_is_refused(tmp_path):
    path = tmp_path / "export.csv"
    path.write_text("", encoding="utf-8")
    with pytest.raises(IngestError):
        read(path)


def test_the_report_serialises_for_the_audit_log():
    report = IngestReport(source="x.csv", rows_read=10, events=8, skipped_non_failures=2)
    assert report.as_dict()["events"] == 8
    assert report.as_dict()["source"] == "x.csv"


def test_a_bare_entity_and_a_webhook_envelope_normalise_the_same_way(tmp_path):
    """The importer emits bare entities; normalize() must treat them identically
    to the envelope a live webhook delivers, or ingest and production diverge."""
    entity = row_to_payment_entity(a_row(), row_no=2)
    envelope = {"entity": "event", "event": "payment.failed",
                "created_at": 1788400000, "payload": {"payment": {"entity": entity}}}
    from_bare = normalize(entity)
    from_envelope = normalize(envelope)
    assert from_bare.error_reason == from_envelope.error_reason
    assert from_bare.amount_paise == from_envelope.amount_paise
    assert from_bare.method == from_envelope.method
