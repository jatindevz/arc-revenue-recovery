"""Persistence: SQLite with forward-only migrations and a tamper-evident audit log.

SQLite is a deliberate choice, not a shortcut. A reviewer clones the repo and
runs one command; requiring a Postgres cluster first is friction that costs more
than it buys at this scale. Concurrency needs are one writer plus readers, which
WAL mode handles. The DDL is plain enough to port if throughput ever demands it.

The audit log is hash-chained: every row commits to the hash of its predecessor,
so deleting or editing a historical action invalidates every hash after it. For
a system that moves money, "we have logs" is weaker than "we can prove the logs
were not edited."
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

GENESIS_HASH = "0" * 64


def _canonical(payload: dict[str, Any]) -> str:
    """Stable serialization. Key order and separators are pinned because the
    hash chain is only meaningful if the same payload always hashes the same."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def chain_hash(prev_hash: str, payload: dict[str, Any]) -> str:
    return hashlib.sha256(f"{prev_hash}|{_canonical(payload)}".encode()).hexdigest()


MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE events (
            event_id TEXT PRIMARY KEY,
            merchant_id TEXT NOT NULL,
            loss_kind TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            amount_paise INTEGER NOT NULL CHECK (amount_paise >= 0),
            currency TEXT NOT NULL,
            method TEXT NOT NULL,
            customer_id TEXT NOT NULL,
            error_reason TEXT,
            error_code TEXT,
            attempt_no INTEGER NOT NULL DEFAULT 1,
            payload TEXT NOT NULL,
            ingested_at TEXT NOT NULL
        );
        CREATE INDEX idx_events_customer ON events(customer_id);
        CREATE INDEX idx_events_occurred ON events(occurred_at);

        CREATE TABLE diagnoses (
            event_id TEXT PRIMARY KEY REFERENCES events(event_id),
            failure_class TEXT NOT NULL,
            retryability TEXT NOT NULL,
            confidence REAL NOT NULL,
            source TEXT NOT NULL,
            taxonomy_version TEXT NOT NULL,
            recoverability_p REAL,
            scorer_version TEXT,
            needs_human INTEGER NOT NULL DEFAULT 0,
            llm_tokens INTEGER NOT NULL DEFAULT 0,
            rationale TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE decisions (
            event_id TEXT NOT NULL REFERENCES events(event_id),
            seq INTEGER NOT NULL,
            arm TEXT NOT NULL,
            action TEXT NOT NULL,
            channel TEXT NOT NULL,
            scheduled_for TEXT NOT NULL,
            expected_value_paise INTEGER NOT NULL,
            expected_cost_paise INTEGER NOT NULL,
            p_success REAL NOT NULL,
            reason_code TEXT NOT NULL,
            policy_version TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            payload TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (event_id, seq)
        );
        CREATE INDEX idx_decisions_due ON decisions(scheduled_for);

        -- The unique index is the idempotency guarantee. At-least-once delivery
        -- from a webhook plus a retrying worker means the same action will be
        -- attempted twice; the database refuses the duplicate rather than
        -- trusting application code to remember.
        CREATE TABLE actions (
            idempotency_key TEXT PRIMARY KEY,
            event_id TEXT NOT NULL REFERENCES events(event_id),
            action TEXT NOT NULL,
            channel TEXT NOT NULL,
            attempted_at TEXT NOT NULL,
            ok INTEGER NOT NULL,
            dry_run INTEGER NOT NULL,
            provider_ref TEXT,
            error TEXT,
            cost_paise INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX idx_actions_event ON actions(event_id);

        CREATE TABLE outcomes (
            event_id TEXT PRIMARY KEY REFERENCES events(event_id),
            arm TEXT NOT NULL,
            outcome TEXT NOT NULL,
            recovered_paise INTEGER NOT NULL DEFAULT 0,
            recovered_at TEXT,
            intervention_cost_paise INTEGER NOT NULL DEFAULT 0,
            attempts_used INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE audit_log (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            actor TEXT NOT NULL,
            event_id TEXT,
            kind TEXT NOT NULL,
            payload TEXT NOT NULL,
            prev_hash TEXT NOT NULL,
            row_hash TEXT NOT NULL
        );
        CREATE INDEX idx_audit_event ON audit_log(event_id);

        CREATE TABLE outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,
            channel TEXT NOT NULL,
            category TEXT NOT NULL,
            template_id TEXT NOT NULL,
            dlt_header TEXT NOT NULL,
            contact_hash TEXT NOT NULL,
            body TEXT NOT NULL,
            queued_at TEXT NOT NULL,
            send_after TEXT NOT NULL,
            sent_at TEXT,
            status TEXT NOT NULL
        );

        -- Contact frequency caps need a customer-level ledger; per-event counts
        -- cannot see that one customer has six failing subscriptions.
        CREATE TABLE contact_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id TEXT NOT NULL,
            channel TEXT NOT NULL,
            sent_at TEXT NOT NULL,
            event_id TEXT
        );
        CREATE INDEX idx_contact_customer ON contact_ledger(customer_id, sent_at);

        CREATE TABLE llm_cache (
            cache_key TEXT PRIMARY KEY,
            response TEXT NOT NULL,
            model TEXT NOT NULL,
            tokens INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );

        -- LLM taxonomy suggestions land here for human approval. They are never
        -- auto-merged into taxonomy.yaml; a model that drifts should not be able
        -- to silently rewrite the rules that gate money movement.
        CREATE TABLE taxonomy_proposals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            error_signature TEXT NOT NULL UNIQUE,
            proposed_class TEXT NOT NULL,
            proposed_retryability TEXT NOT NULL,
            confidence REAL NOT NULL,
            rationale TEXT,
            occurrences INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL
        );

        CREATE TABLE downtimes (
            id TEXT PRIMARY KEY,
            method TEXT NOT NULL,
            instrument TEXT,
            severity TEXT,
            status TEXT NOT NULL,
            begin_at TEXT,
            end_at TEXT,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            policy_version TEXT,
            taxonomy_version TEXT,
            gateway_mode TEXT,
            dry_run INTEGER,
            n_events INTEGER DEFAULT 0,
            notes TEXT
        );
        """,
    ),
    (
        2,
        """
        -- The outbox recorded only the registered DLT template id. That is the
        -- compliance-relevant identifier, but an operator debugging a bad message
        -- also needs the internal template alias, and deriving one from the other
        -- means reading config that may have changed since. Store both.
        ALTER TABLE outbox ADD COLUMN dlt_template_id TEXT;
        UPDATE outbox SET dlt_template_id = template_id WHERE dlt_template_id IS NULL;
        """,
    ),
]
