"""Store facade: connection management, migrations, and the audit chain."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from arc.store.schema import GENESIS_HASH, MIGRATIONS, chain_hash


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


class Store:
    """Thread-safe SQLite wrapper.

    One connection guarded by a lock rather than a pool. At this write volume a
    pool adds contention bugs without adding throughput, and SQLite serialises
    writers anyway.
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._migrate()

    # -- lifecycle -----------------------------------------------------------
    def _migrate(self) -> None:
        with self._lock:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            applied = {
                r["version"]
                for r in self._conn.execute("SELECT version FROM schema_migrations")
            }
            for version, ddl in MIGRATIONS:
                if version in applied:
                    continue
                self._conn.executescript(ddl)
                self._conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, utcnow().isoformat()),
                )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params))

    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: tuple = ()) -> None:
        with self.tx() as conn:
            conn.execute(sql, params)

    # -- audit chain ---------------------------------------------------------
    def audit(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        actor: str = "arc",
        event_id: str | None = None,
    ) -> str:
        """Append one hash-chained audit row and return its hash.

        Read of the tip and the insert share a transaction, so two concurrent
        writers cannot both chain off the same predecessor and fork the chain.
        """
        with self.tx() as conn:
            tip = conn.execute(
                "SELECT row_hash FROM audit_log ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            prev = tip["row_hash"] if tip else GENESIS_HASH
            record = {
                "ts": utcnow().isoformat(),
                "actor": actor,
                "event_id": event_id,
                "kind": kind,
                "payload": payload,
            }
            row_hash = chain_hash(prev, record)
            conn.execute(
                "INSERT INTO audit_log (ts, actor, event_id, kind, payload, prev_hash, row_hash)"
                " VALUES (?,?,?,?,?,?,?)",
                (
                    record["ts"],
                    actor,
                    event_id,
                    kind,
                    json.dumps(payload, sort_keys=True, default=str),
                    prev,
                    row_hash,
                ),
            )
        return row_hash

    def verify_audit_chain(self) -> tuple[bool, str | None]:
        """Recompute the whole chain. Returns ``(ok, first_bad_description)``.

        Exposed on the admin API and asserted in the test suite. An audit log
        nobody verifies is decoration.
        """
        prev = GENESIS_HASH
        for row in self.query("SELECT * FROM audit_log ORDER BY seq ASC"):
            record = {
                "ts": row["ts"],
                "actor": row["actor"],
                "event_id": row["event_id"],
                "kind": row["kind"],
                "payload": json.loads(row["payload"]),
            }
            if row["prev_hash"] != prev:
                return False, f"seq={row['seq']} prev_hash mismatch"
            expected = chain_hash(prev, record)
            if expected != row["row_hash"]:
                return False, f"seq={row['seq']} row_hash mismatch (content altered)"
            prev = row["row_hash"]
        return True, None
