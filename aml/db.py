"""Store AML transactions, quarantined rows, alerts, cases, and ingest runs in SQLite.

Provides connection setup, 5-table schema creation, and idempotent transaction inserts.
"""

from pathlib import Path
import json
import sqlite3
from typing import Any

# Index (customer_id, timestamp) so rolling window queries scan one customer range instead of the full table.
SCHEMA = """
CREATE TABLE IF NOT EXISTS transactions (
    tx_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    tx_type TEXT NOT NULL,
    amount REAL NOT NULL,
    direction TEXT NOT NULL,
    channel TEXT NOT NULL,
    counterparty_id TEXT,
    country TEXT,
    raw_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_transactions_customer_ts
ON transactions (customer_id, timestamp);

CREATE TABLE IF NOT EXISTS quarantined_transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tx_id TEXT,
    raw_payload TEXT NOT NULL,
    error_reason TEXT NOT NULL,
    quarantined_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cases (
    case_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    status TEXT NOT NULL,
    severity TEXT NOT NULL,
    assignee TEXT,
    disposition TEXT,
    notes TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alerts (
    alert_id TEXT PRIMARY KEY,
    case_id TEXT,
    rule_id TEXT NOT NULL,
    tx_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    severity TEXT NOT NULL,
    ruleset_hash TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ingest_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    total_rows INTEGER NOT NULL,
    inserted INTEGER NOT NULL,
    duplicates_skipped INTEGER NOT NULL,
    quarantined INTEGER NOT NULL,
    alerts_created INTEGER NOT NULL DEFAULT 0,
    cases_opened INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""


def get_connection(db_path: str | Path) -> sqlite3.Connection:
    """Open a SQLite connection configured for row-by-name access and engine locking.

    Sets sqlite3.Row factory and disables same-thread restriction because the engine serializes access with an RLock.
    """
    # Allow cross-thread use because FastAPI worker threads share one engine connection under RLock.
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def create_schema(conn: sqlite3.Connection) -> None:
    """Initialize the five core AML tables and customer-timestamp index if absent.

    Executes the idempotent DDL script on the given SQLite connection and commits the transaction.
    """
    conn.executescript(SCHEMA)
    conn.commit()


def insert_transaction(conn: sqlite3.Connection, tx: dict[str, Any]) -> bool:
    """Store one valid transaction without creating duplicate records on batch replay.

    Executes a parameterized INSERT with ON CONFLICT(tx_id) DO NOTHING and returns True when a new row is stored.
    """
    # Ignore duplicate tx_id values at the database level so replaying a batch never double-counts transactions.
    cur = conn.execute(
        """INSERT INTO transactions
           (tx_id, customer_id, timestamp, tx_type, direction, amount, country, channel, counterparty_id, raw_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(tx_id) DO NOTHING""",
        (
            tx["tx_id"],
            tx["customer_id"],
            tx["timestamp"],
            tx["tx_type"],
            tx["direction"],
            tx["amount"],
            tx.get("country"),
            tx["channel"],
            tx.get("counterparty_id"),
            tx.get("raw_json"),
        ),
    )
    return cur.rowcount > 0


def quarantine_transaction(
    conn: sqlite3.Connection,
    raw_row: Any,
    error_reason: str,
    quarantined_at: str,
) -> None:
    """Store one malformed transaction payload in quarantined_transactions for audit inspection.

    Extracts tx_id when present, serializes raw_row to JSON, and writes the failure reason with a UTC timestamp.
    """
    raw_tx_id = raw_row.get("tx_id") if isinstance(raw_row, dict) else None
    tx_id = str(raw_tx_id).strip() if raw_tx_id is not None else None
    payload = json.dumps(raw_row, sort_keys=True, default=str)
    conn.execute(
        """INSERT INTO quarantined_transactions (tx_id, raw_payload, error_reason, quarantined_at)
           VALUES (?, ?, ?, ?)""",
        (tx_id or None, payload, error_reason, quarantined_at),
    )


def record_ingest_run(
    conn: sqlite3.Connection,
    total_rows: int,
    inserted: int,
    duplicates_skipped: int,
    quarantined: int,
    alerts_created: int,
    cases_opened: int,
    created_at: str,
) -> int:
    """Record summary metrics for one completed batch ingest run.

    Inserts row counts, alert counts, and case counts into ingest_runs and returns the new run_id.
    """
    cur = conn.execute(
        """INSERT INTO ingest_runs
           (total_rows, inserted, duplicates_skipped, quarantined, alerts_created, cases_opened, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (total_rows, inserted, duplicates_skipped, quarantined, alerts_created, cases_opened, created_at),
    )
    return int(cur.lastrowid)


def insert_alert(conn: sqlite3.Connection, alert: dict[str, Any]) -> bool:
    """Store one triggered alert with its evidence snapshot without duplicating on replay.

    Uses ON CONFLICT(alert_id) DO NOTHING on version-scoped alert_id and returns True when inserted.
    """
    # Ignore duplicate alert_id values so replaying a batch with the same rule version stays idempotent.
    cur = conn.execute(
        """INSERT INTO alerts
           (alert_id, case_id, rule_id, tx_id, customer_id, severity, ruleset_hash, evidence_json, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(alert_id) DO NOTHING""",
        (
            alert["alert_id"],
            alert.get("case_id"),
            alert["rule_id"],
            alert["tx_id"],
            alert["customer_id"],
            alert["severity"],
            alert["ruleset_hash"],
            alert["evidence_json"],
            alert["created_at"],
        ),
    )
    return cur.rowcount > 0
