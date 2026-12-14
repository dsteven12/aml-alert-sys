"""Store AML transactions, quarantined rows, alerts, cases, and ingest runs in SQLite.

Provides connection setup, 5-table schema creation, and idempotent transaction inserts.
"""

from pathlib import Path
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
