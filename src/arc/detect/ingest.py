"""Ingest real merchant data instead of generated events.

The default demo path generates its own failures, which is the only way to have a
counterfactual when no public dataset of *interventions and their outcomes*
exists (see ``docs/DATASET.md``). This module is the other door: point ARC at a
real export of failed payments and run the same pipeline over it.

Two formats, for two different situations.

**JSON Lines** — one Razorpay webhook envelope, or one bare payment entity, per
line. This is the format you get from replaying captured webhooks, and it needs no
mapping at all because ``normalize()`` already accepts both shapes. If you have
webhook logs, this is the honest path: it exercises exactly the code that runs in
production.

**CSV** — the shape of a Razorpay dashboard payments export. This is what a
merchant can actually produce without engineering help, which is why it is
supported despite being lossier: an export has no ``attempt_no``, so every row
looks like a first attempt, and it has no subscription linkage unless the merchant
included it.

Three rules this module will not bend:

1. **Nothing is invented.** A row with no error reason is ingested with no error
   reason, which means the taxonomy will fail to resolve it and the event goes to
   human review. Filling in a plausible-looking default would manufacture a
   diagnosis, and the whole design rests on never guessing silently.
2. **Contact details are hashed at the boundary.** A real export contains phone
   numbers and email addresses. ``normalize()`` stores a SHA-256 digest of the
   phone and nothing else identifying; this module additionally drops the email
   before the payload is retained, because there is no feature that uses it and a
   field nobody reads is a field nobody notices leaking.
3. **A malformed row fails loudly and by row number.** Skipping bad rows silently
   would make a 40%-dropped import look like a successful one.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

# Razorpay's payments export uses these column names. Aliases cover the common
# variants people produce when they re-export through a spreadsheet.
_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "id": ("id", "payment_id", "razorpay_payment_id"),
    "amount": ("amount", "amount_paise", "amount_in_paise"),
    "currency": ("currency",),
    "status": ("status",),
    "method": ("method", "payment_method"),
    "created_at": ("created_at", "created", "timestamp", "failed_at"),
    "customer_id": ("customer_id", "cust_id"),
    "order_id": ("order_id",),
    "invoice_id": ("invoice_id",),
    "subscription_id": ("subscription_id", "sub_id"),
    "token_id": ("token_id",),
    "contact": ("contact", "phone", "customer_phone"),
    "bank": ("bank",),
    "vpa": ("vpa", "upi_id"),
    "international": ("international",),
    "error_code": ("error_code",),
    "error_description": ("error_description", "description"),
    "error_source": ("error_source",),
    "error_step": ("error_step",),
    "error_reason": ("error_reason", "reason"),
    "card_last4": ("card_last4", "last4"),
    "card_network": ("card_network", "network"),
    "card_type": ("card_type",),
    "card_issuer": ("card_issuer", "issuer"),
}

REQUIRED = ("id", "amount")

# Dropped rather than carried. Nothing downstream reads them and a retained
# identifier is a retained liability.
_DISCARD = ("email", "customer_email", "notes", "description_raw")


class IngestError(Exception):
    """Raised with a row number so a bad import is diagnosable."""


@dataclass
class IngestReport:
    """What an import actually did, including what it refused."""

    source: str
    rows_read: int = 0
    events: int = 0
    skipped_non_failures: int = 0
    missing_error_reason: int = 0
    problems: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "rows_read": self.rows_read,
            "events": self.events,
            "skipped_non_failures": self.skipped_non_failures,
            "missing_error_reason": self.missing_error_reason,
            "problems": self.problems,
        }


def _pick(row: dict[str, str], canonical: str) -> str | None:
    for name in _COLUMN_ALIASES.get(canonical, (canonical,)):
        for key in (name, name.upper(), name.title()):
            if key in row and str(row[key]).strip() != "":
                return str(row[key]).strip()
    return None


def _int_or_none(value: str | None) -> int | None:
    if value is None:
        return None
    cleaned = value.replace(",", "").replace("₹", "").strip()
    try:
        return int(float(cleaned))
    except ValueError:
        return None


def row_to_payment_entity(row: dict[str, str], *, row_no: int) -> dict[str, Any]:
    """Map one CSV row onto the bare Razorpay payment-entity shape.

    Bare rather than a full webhook envelope because ``normalize()`` accepts both,
    and constructing a fake envelope would imply this data arrived over a signed
    webhook when it did not.
    """
    payment_id = _pick(row, "id")
    amount = _int_or_none(_pick(row, "amount"))
    if not payment_id:
        raise IngestError(f"row {row_no}: no payment id column (looked for {_COLUMN_ALIASES['id']})")
    if amount is None:
        raise IngestError(f"row {row_no}: amount is missing or not a number")

    error = {
        key: _pick(row, f"error_{key}") if key != "code" else _pick(row, "error_code")
        for key in ("code", "description", "source", "step", "reason")
    }
    error = {k: v for k, v in error.items() if v}

    card = {
        "last4": _pick(row, "card_last4"),
        "network": _pick(row, "card_network"),
        "type": _pick(row, "card_type"),
        "issuer": _pick(row, "card_issuer"),
    }
    card = {k: v for k, v in card.items() if v}

    international = (_pick(row, "international") or "").lower() in {"true", "1", "yes"}
    entity: dict[str, Any] = {
        "id": payment_id,
        "entity": "payment",
        "amount": amount,
        "currency": _pick(row, "currency") or "INR",
        "status": _pick(row, "status") or "failed",
        "method": _pick(row, "method") or "unknown",
        "created_at": _int_or_none(_pick(row, "created_at")),
        "customer_id": _pick(row, "customer_id"),
        "order_id": _pick(row, "order_id"),
        "invoice_id": _pick(row, "invoice_id"),
        "subscription_id": _pick(row, "subscription_id"),
        "token_id": _pick(row, "token_id"),
        "contact": _pick(row, "contact"),
        "bank": _pick(row, "bank"),
        "vpa": _pick(row, "vpa"),
        "international": international,
    }
    if error:
        entity["error"] = error
    if card:
        entity["card"] = card
    return {k: v for k, v in entity.items() if v is not None}


def read_csv(path: Path, *, report: IngestReport) -> Iterator[dict[str, Any]]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise IngestError("the CSV has no header row")
        for row_no, row in enumerate(reader, start=2):
            report.rows_read += 1
            for key in _DISCARD:
                row.pop(key, None)
            status = (_pick(row, "status") or "failed").lower()
            if status not in {"failed", "", "unpaid", "halted", "pending"}:
                # A captured payment is not a recovery opportunity. Counted so a
                # merchant can see the export was mostly successes.
                report.skipped_non_failures += 1
                continue
            entity = row_to_payment_entity(row, row_no=row_no)
            if not (entity.get("error") or {}).get("reason"):
                report.missing_error_reason += 1
            report.events += 1
            yield entity


def read_jsonl(path: Path, *, report: IngestReport) -> Iterator[dict[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        for row_no, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            report.rows_read += 1
            try:
                body = json.loads(line)
            except json.JSONDecodeError as exc:
                raise IngestError(f"line {row_no}: not valid JSON ({exc})") from exc
            if not isinstance(body, dict):
                raise IngestError(f"line {row_no}: expected an object, got {type(body).__name__}")
            _strip_identifiers(body)
            report.events += 1
            yield body


def _strip_identifiers(body: dict[str, Any]) -> None:
    """Drop fields nothing downstream reads, at both envelope and entity level."""
    nested = body.get("payload")
    entity = None
    if isinstance(nested, dict):
        payment = nested.get("payment")
        if isinstance(payment, dict) and isinstance(payment.get("entity"), dict):
            entity = payment["entity"]
    for key in _DISCARD:
        body.pop(key, None)
        if entity is not None:
            entity.pop(key, None)


def read(path: Path) -> tuple[list[dict[str, Any]], IngestReport]:
    """Read a real export into payloads the normalizer already understands.

    Format is chosen by suffix rather than sniffed, because a silent misread of a
    payments file is worse than an error message.
    """
    if not path.exists():
        raise IngestError(f"{path} does not exist")
    report = IngestReport(source=str(path))
    suffix = path.suffix.lower()
    if suffix in {".jsonl", ".ndjson"}:
        rows = list(read_jsonl(path, report=report))
    elif suffix == ".csv":
        rows = list(read_csv(path, report=report))
    else:
        raise IngestError(
            f"unsupported extension {suffix!r}; use .csv for a dashboard export "
            "or .jsonl for captured webhook bodies"
        )
    if not rows:
        raise IngestError(f"{path} produced no failure events from {report.rows_read} rows")
    return rows, report
